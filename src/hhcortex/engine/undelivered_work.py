from __future__ import annotations

import datetime as dt
import inspect
import logging
from dataclasses import dataclass, field
from typing import Any

from hhcortex import locale
from hhcortex.domain import constants as domain_constants
from hhcortex.domain.models import Artifact, NodeRun, Run
from hhcortex.domain.run import run_repository_contexts

from .human_context import _new_artifact, _set_artifact_body

UNDELIVERED_CHANGES_ARTIFACT = "undelivered-changes"
UNDELIVERED_FILES_LISTED = 20

UNDELIVERED_CHANGES_EVENT = getattr(
    domain_constants, "RunEventUndeliveredChanges", "workspace.undelivered_changes"
)
MAX_SOP_ARTIFACT_BYTES = getattr(domain_constants, "MaxSOPArtifactBytes", 20 * 1024 * 1024)
MAX_INLINE_RUNNER_ARTIFACT_BYTES = getattr(
    domain_constants, "MaxInlineRunnerArtifactBytes", 1024 * 1024
)

_log = logging.getLogger(__name__)


@dataclass
class _UndeliveredFile:
    path: str = ""
    added: int = 0
    deleted: int = 0


@dataclass
class _UndeliveredWork:
    diff: bytes = b""
    files: list[_UndeliveredFile] = field(default_factory=list)
    unpushed_commits: int = 0
    base_commit: str = ""
    base_ref: str = ""

    def empty(self) -> bool:
        return not self.diff and not self.files and self.unpushed_commits == 0


def _lang(r: Run) -> str:
    code = getattr(getattr(r, "execution_context", None), "language", "") or ""
    return locale.ENGLISH if str(code).strip().lower() == locale.ENGLISH else locale.CHINESE


def _repository_workspace_path(workspace: str, rc: Any) -> str:
    import os

    directory = (getattr(rc, "workspace_dir", "") or "").strip()
    if directory:
        return os.path.join(workspace, directory.replace("/", os.sep))
    return workspace


def _detect_undelivered_work(ctx: Any, directory: str) -> _UndeliveredWork:
    """Lazily call hhcortex.gitwork when available, degrading to empty work."""
    try:
        from hhcortex.gitwork import workspace_inspection  # type: ignore[attr-defined]

        fn = getattr(workspace_inspection, "detect_undelivered_work_context", None)
        if fn is None:
            fn = getattr(workspace_inspection, "detect_undelivered_work", None)
        if fn is not None:
            work = fn(ctx, directory)
            return _coerce_work(work)
    except Exception:
        return _UndeliveredWork()
    return _UndeliveredWork()


def _coerce_work(work: Any) -> _UndeliveredWork:
    if work is None:
        return _UndeliveredWork()
    if isinstance(work, _UndeliveredWork):
        return work
    files = [
        _UndeliveredFile(
            path=getattr(f, "path", ""),
            added=int(getattr(f, "added", 0) or 0),
            deleted=int(getattr(f, "deleted", 0) or 0),
        )
        for f in (getattr(work, "files", None) or [])
    ]
    diff = getattr(work, "diff", b"") or b""
    if isinstance(diff, str):
        diff = diff.encode("utf-8")
    out = _UndeliveredWork(
        diff=diff,
        files=files,
        unpushed_commits=int(getattr(work, "unpushed_commits", 0) or 0),
        base_commit=str(getattr(work, "base_commit", "") or ""),
        base_ref=str(getattr(work, "base_ref", "") or ""),
    )
    return out


def _with_checkout_root(workspace: str) -> Any:
    try:
        from hhcortex.gitwork.worktree_metadata import with_workspace_checkout_root

        return with_workspace_checkout_root(None, workspace)
    except Exception:
        return None


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def last_finished_node(r: Run) -> tuple[str, int]:
    """Return the node whose deliverables the run page shows last."""
    node_id = ""
    latest: NodeRun | None = None
    for nid, nr in (r.nodes or {}).items():
        if nr is None or nr.status != "succeeded":
            continue
        finished = nr.finished_at or dt.datetime.min.replace(tzinfo=dt.UTC)
        latest_finished = (
            (latest.finished_at or dt.datetime.min.replace(tzinfo=dt.UTC))
            if latest is not None
            else None
        )
        if latest is None or finished > latest_finished or (
            finished == latest_finished and nid > node_id
        ):
            node_id, latest = nid, nr
    if latest is None:
        return "", 0
    return node_id, latest.attempt


def undelivered_work_note(lang: str, label: str, work: Any) -> str:
    files = list(getattr(work, "files", None) or [])
    added = sum(int(getattr(f, "added", 0) or 0) for f in files)
    deleted = sum(int(getattr(f, "deleted", 0) or 0) for f in files)
    paths = [getattr(f, "path", "") for f in files]
    parts: list[str] = []
    parts.append(
        locale.text(
            lang,
            f"仓库 {label} 有 {len(files)} 个文件改动（+{added}/-{deleted}）",
            f"repository {label} has {len(files)} changed files (+{added}/-{deleted})",
        )
    )
    unpushed = int(getattr(work, "unpushed_commits", 0) or 0)
    if unpushed > 0:
        parts.append(
            locale.text(
                lang,
                f"，其中含 {unpushed} 个未推送的本地提交",
                f", including {unpushed} unpushed local commits",
            )
        )
    if len(paths) > UNDELIVERED_FILES_LISTED:
        parts.append(
            locale.text(
                lang,
                "：" + ", ".join(paths[:UNDELIVERED_FILES_LISTED]) + " 等",
                ": " + ", ".join(paths[:UNDELIVERED_FILES_LISTED]) + " and more",
            )
        )
    elif paths:
        parts.append(locale.text(lang, "：" + ", ".join(paths), ": " + ", ".join(paths)))
    return "".join(parts)


def undelivered_base_hint(lang: str, work: Any) -> str:
    base_commit = str(getattr(work, "base_commit", "") or "")
    base_ref = str(getattr(work, "base_ref", "") or "")
    if base_commit == "":
        return locale.text(lang, "（diff 基于空仓库）", " (the diff applies to an empty repository)")
    commit = base_commit[:12] if len(base_commit) > 12 else base_commit
    if base_ref:
        zh = f"（diff 基于 {base_ref} 上的提交 {commit}：git checkout {commit} 后 git apply）"
        en = f" (the diff applies to commit {commit} on {base_ref}: git checkout {commit}, then git apply)"
        return locale.text(lang, zh, en)
    return locale.text(
        lang,
        f"（diff 基于提交 {commit}：git checkout {commit} 后 git apply）",
        f" (the diff applies to commit {commit}: git checkout {commit}, then git apply)",
    )


class UndeliveredWorkMixin:
    """Engine methods for undelivered work."""

    async def record_undelivered_work(self, run_id: str) -> None:
        r = await self.repo.runs.run_state(run_id)
        if r is None:
            return
        parent_run_id = getattr(r.execution_context, "parent_run_id", "") or ""
        default_runner = await _maybe_await(self.default_execution_runner(r))
        foreign = await _maybe_await(self.foreign_workspace_bind(r))
        if parent_run_id != "" or default_runner != "" or foreign:
            return
        with self.run_env_mu:
            env = self.run_envs.get(run_id)
        if env is None:
            return
        workspace = env.workspace() if callable(getattr(env, "workspace", None)) else env.workspace
        await self.archive_undelivered_work(r, workspace)

    async def archive_undelivered_work(self, r: Run, workspace: str) -> None:
        lang = _lang(r)
        owner, attempt = last_finished_node(r)
        artifacts: list[Artifact] = []
        notes: list[str] = []
        ctx = _with_checkout_root(workspace)
        for rc in run_repository_contexts(r):
            if rc.read_only or (rc.clone_url or "").strip() == "":
                continue
            work = await _maybe_await(
                _detect_undelivered_work(ctx, _repository_workspace_path(workspace, rc))
            )
            if work.empty():
                continue
            name = "undelivered.patch"
            if rc.workspace_dir:
                name = f"undelivered-{rc.workspace_dir}.patch"
            label = (rc.name or "").strip() or (rc.workspace_dir or "").strip()
            if label == "":
                label = locale.text(lang, "工作区", "workspace")
            note = undelivered_work_note(lang, label, work)
            try:
                artifact = await self.undelivered_work_artifact(
                    lang, r.id, owner, attempt, name, rc.workspace_dir, work.diff
                )
            except Exception as exc:
                _log.warning("archive undelivered work %s/%s: %s", r.id, rc.name, exc)
                note += locale.text(
                    lang,
                    f"（完整 diff 未能另存：{exc}）",
                    f" (the full diff could not be saved: {exc})",
                )
            else:
                artifacts.append(artifact)
                note += undelivered_base_hint(lang, work)
            notes.append(note)
        if not notes:
            return
        message = locale.text(
            lang,
            "代码改动没有推送到远端仓库，运行结束后工作区会被回收：",
            "Code changes were not pushed to a remote repository, and the workspace is reclaimed after the run: ",
        )
        message += locale.text(lang, "；", "; ").join(notes) + locale.text(lang, "。", ".")
        if artifacts:
            message += locale.text(
                lang,
                f"找回方式任选其一：下载运行产物 {UNDELIVERED_CHANGES_ARTIFACT} 里的完整 diff，"
                "在仓库里检出上面注明的提交后 git apply；或在运行详情点「恢复工作区」找回文件。之后再提交并推送。",
                f" To recover them, either download the full diff in the {UNDELIVERED_CHANGES_ARTIFACT} "
                "artifact, check out the commit named above in the repository and git apply it, or click "
                "Restore workspace on the run details page. Then commit and push.",
            )
        else:
            message += locale.text(
                lang,
                "可以在运行详情点「恢复工作区」找回文件，再提交并推送。",
                " Click Restore workspace on the run details page to recover the files, then commit and push.",
            )

        async def mutate(c: Run) -> None:
            c.artifacts = list(c.artifacts or []) + list(artifacts)
            self.event(c, owner, UNDELIVERED_CHANGES_EVENT, message)

        await self.update_run(r.id, mutate)

    async def undelivered_work_artifact(
        self,
        lang: str,
        run_id: str,
        node_id: str,
        attempt: int,
        name: str,
        directory: str,
        diff: bytes,
    ) -> Artifact:
        if len(diff) > MAX_SOP_ARTIFACT_BYTES:
            raise ValueError(
                locale.text(
                    lang,
                    f"diff 有 {len(diff)} 字节，超过 {MAX_SOP_ARTIFACT_BYTES >> 20} MiB 产物上限",
                    f"the diff is {len(diff)} bytes, over the {MAX_SOP_ARTIFACT_BYTES >> 20} MiB artifact limit",
                )
            )
        artifact = _new_artifact(
            run_id, node_id, attempt, UNDELIVERED_CHANGES_ARTIFACT, name, "text/x-diff", None
        )
        artifact.repository_dir = directory
        if len(diff) <= MAX_INLINE_RUNNER_ARTIFACT_BYTES:
            _set_artifact_body(artifact, diff)
            return artifact
        blob = await self.repo.runs.save_artifact_blob(run_id, artifact.id, diff)
        artifact.blob_id = getattr(blob, "id", "")
        artifact.size = getattr(blob, "size", len(diff))
        artifact.sha256 = getattr(blob, "sha256", "")
        return artifact


__all__ = [
    "UNDELIVERED_CHANGES_ARTIFACT",
    "UNDELIVERED_FILES_LISTED",
    "UndeliveredWorkMixin",
    "last_finished_node",
    "undelivered_base_hint",
    "undelivered_work_note",
]