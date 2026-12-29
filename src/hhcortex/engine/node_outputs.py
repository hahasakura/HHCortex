"""Node output sources: workspace checkouts and runner-reported outputs."""

from __future__ import annotations

import hashlib
import os
import posixpath
import stat
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from hhcortex.domain import constants as domain_constants
from hhcortex.domain.ids import ErrArtifactTooLarge, MaxInlineRunnerArtifactBytes, MaxSOPArtifactBytes
from hhcortex.domain.models import ArtifactBlob, RepositoryContext, RunnerInputFile

ERR_OUTPUT_NOT_REGULAR = "is not a regular file"
ERR_OUTPUT_TOO_LARGE = f"超过产物大小上限 {MaxSOPArtifactBytes >> 20} MiB"
ERR_LEGACY_OUTPUT_TOO_LARGE = (
    f"超过旧版执行机器的 {MaxInlineRunnerArtifactBytes >> 20} MiB 单文件回传限制，"
    f"请将执行机器升级到 {getattr(domain_constants, 'RunnerVersionArtifactTransfer', '0.13.0')}"
)
ERR_ARTIFACT_TRANSFER = "产物交接失败"
ERR_STALE_ARTIFACT_OUTPUT = "产物仍是上一次执行留下的文件，请为本次执行重新生成"


class OutputNotRegularError(ValueError):
    def __init__(self) -> None:
        super().__init__(ERR_OUTPUT_NOT_REGULAR)


class OutputTooLargeError(ValueError):
    def __init__(self) -> None:
        super().__init__(ERR_OUTPUT_TOO_LARGE)


class LegacyOutputTooLargeError(ValueError):
    def __init__(self) -> None:
        super().__init__(ERR_LEGACY_OUTPUT_TOO_LARGE)


class ArtifactTransferError(RuntimeError):
    def __init__(self, detail: str | None = None) -> None:
        if detail is None:
            super().__init__(ERR_ARTIFACT_TRANSFER)
        else:
            super().__init__(ERR_ARTIFACT_TRANSFER + "：" + detail)


class StaleArtifactOutputError(RuntimeError):
    def __init__(self) -> None:
        super().__init__(ERR_STALE_ARTIFACT_OUTPUT)


def _stale_error() -> BaseException:
    try:
        from hhcortex.runtime.workspace_artifacts import ErrStaleArtifactOutput

        return ErrStaleArtifactOutput()
    except Exception:
        return StaleArtifactOutputError()


def _workspace_content_sha(content: str) -> str:
    try:
        from hhcortex.runtime.workspace_edit import workspace_content_sha

        return workspace_content_sha(content)
    except Exception:
        return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


class WorkspaceOutputs:
    """Workspace outputs for a node."""

    def __init__(self, workspace: str) -> None:
        self.root = workspace

    def __str__(self) -> str:
        return self.root

    def open_file(self, rel: str) -> tuple[Any, int]:
        root = os.path.abspath(self.root)
        clean = (rel or "").replace("\\", "/")
        target = os.path.join(root, *clean.split("/")) if clean else root
        info = os.stat(target)
        if not stat.S_ISREG(info.st_mode):
            raise OutputNotRegularError()
        if info.st_size > MaxSOPArtifactBytes:
            raise OutputTooLargeError()
        file = open(target, "rb")
        return file, info.st_size

    def read_file(self, rel: str) -> bytes:
        file, _size = self.open_file(rel)
        try:
            return _read_workspace_output(file)
        finally:
            file.close()

    async def repository_patch(self, dir_name: str) -> bytes | None:
        from .repository_patch import collect_repository_patch
        from .repository_workspace import repository_workspace_path

        rc = RepositoryContext(workspace_dir=dir_name or "")
        patch = await collect_repository_patch(self.root, repository_workspace_path(self.root, rc))
        if patch is None:
            return b""
        if isinstance(patch, str):
            return patch.encode("utf-8")
        return bytes(patch)


workspace_outputs = WorkspaceOutputs
workspaceOutputs = WorkspaceOutputs


def _read_workspace_output(file: Any) -> bytes:
    content = file.read(MaxSOPArtifactBytes + 1)
    if isinstance(content, str):
        content = content.encode("utf-8")
    if len(content) > MaxSOPArtifactBytes:
        raise OutputTooLargeError()
    return content


class ArchivedWorkspaceOutputs(WorkspaceOutputs):
    """Archived workspace outputs for a node."""

    def __init__(
        self,
        workspace: str,
        baseline: dict[str, Any] | None = None,
        save: Callable[[str, Any], Any] | None = None,
    ) -> None:
        super().__init__(workspace)
        self.baseline = baseline or {}
        self.save = save

    def open_file(self, rel: str) -> tuple[Any, int]:
        file, size = super().open_file(rel)
        if rel not in self.baseline or self.baseline[rel] is None:
            return file, size
        try:
            info = os.fstat(file.fileno())
            unchanged = self.baseline_unchanged(rel, info)
        except OSError:
            file.close()
            raise
        if unchanged:
            file.close()
            raise _stale_error()
        return file, size

    def baseline_unchanged(self, rel: str, info: os.stat_result) -> bool:
        unchanged = getattr(self.baseline, "unchanged", None)
        if callable(unchanged):
            try:
                return bool(unchanged(rel, info))
            except Exception:
                pass
        before = self.baseline.get(rel)
        if before is None:
            return False
        try:
            return (
                before.st_dev == info.st_dev
                and before.st_ino == info.st_ino
                and before.st_size == info.st_size
                and before.st_mtime_ns == info.st_mtime_ns
            )
        except AttributeError:
            return before == info

    async def archive_file(self, rel: str, artifact_id: str) -> tuple[bytes | None, ArtifactBlob]:
        file, size = self.open_file(rel)
        try:
            if size <= MaxInlineRunnerArtifactBytes:
                content = _read_workspace_output(file)
                return content, ArtifactBlob()
            if self.save is None:
                raise ArtifactTransferError("artifact save is not configured")
            try:
                blob = self.save(artifact_id, file)
                if hasattr(blob, "__await__"):
                    blob = await blob
            except Exception as err:
                too_large = (
                    err is ErrArtifactTooLarge
                    or type(err).__name__ == "DomainError" and str(err) == str(ErrArtifactTooLarge)
                    or str(err) == str(ErrArtifactTooLarge)
                )
                if too_large:
                    raise OutputTooLargeError() from err
                raise ArtifactTransferError(str(err)) from err
            return None, blob if isinstance(blob, ArtifactBlob) else ArtifactBlob(
                id=getattr(blob, "id", ""),
                size=getattr(blob, "size", 0),
                sha256=getattr(blob, "sha256", ""),
            )
        finally:
            file.close()


archivedWorkspaceOutputs = ArchivedWorkspaceOutputs


def _is_archived(outputs: Any) -> bool:
    return isinstance(outputs, ArchivedWorkspaceOutputs) or (
        hasattr(outputs, "archive_file") and hasattr(outputs, "baseline")
    )


def _is_reported(outputs: Any) -> bool:
    return isinstance(outputs, ReportedOutputs)


def _reported_artifact_blob(outputs: Any, rel: str) -> tuple[ArtifactBlob, bool]:
    if _is_reported(outputs):
        return outputs.artifact_blob(rel)
    return ArtifactBlob(), False


def reported_artifact_blob(outputs: Any, rel: str) -> tuple[ArtifactBlob, bool]:
    return _reported_artifact_blob(outputs, rel)


def check_artifact_output(outputs: Any, rel: str) -> None:
    _blob, ok = _reported_artifact_blob(outputs, rel)
    if ok:
        return
    if _is_archived(outputs):
        file, _size = outputs.open_file(rel)
        file.close()
        return
    outputs.read_file(rel)
    return


async def _maybe_await(value: Any) -> Any:
    if hasattr(value, "__await__"):
        return await value
    return value


async def collect_output_file(outputs: Any, rel: str, artifact_id: str) -> tuple[bytes | None, ArtifactBlob]:
    if _is_archived(outputs):
        return await _maybe_await(outputs.archive_file(rel, artifact_id))
    blob, ok = _reported_artifact_blob(outputs, rel)
    if ok and blob.size > MaxInlineRunnerArtifactBytes:
        return None, blob
    content = outputs.read_file(rel)
    if isinstance(content, str):
        content = content.encode("utf-8")
    return content, ArtifactBlob()


class ReportedOutputs:
    """Reported outputs for a node."""

    def __init__(self, inputs: list[Any] | None = None) -> None:
        self.inputs = list(inputs or [])
        self.stale_inputs: list[str] = []
        self.previous_outputs: dict[str, dict[str, bool]] = {}
        self.fresh_outputs: dict[str, str] = {}
        self.transfer = False
        self.open_blob: Callable[[str], Any] | None = None
        self.mu = threading.Lock()
        self.files: dict[str, str] = {}
        self.blobs: dict[str, ArtifactBlob] = {}
        self.errors: dict[str, str] = {}
        self.too_large: dict[str, bool] = {}
        self.patches: dict[str, str] = {}
        self.recovered: list[str] = []
        self.reset()

    def reset(self) -> None:
        with self.mu:
            self.files = {}
            self.blobs = {}
            self.errors = {}
            self.too_large = {}
            self.patches = {}
            self.recovered = []

    def absorb(self, outputs: Any) -> None:
        if outputs is None:
            return
        fresh_list = getattr(outputs, "fresh_output_files", None) or []
        fresh = {rel: True for rel in fresh_list if isinstance(rel, str)}
        files = getattr(outputs, "files", None) or {}
        file_blobs = getattr(outputs, "file_blobs", None) or {}
        file_errors = getattr(outputs, "file_errors", None) or {}
        too_large = getattr(outputs, "too_large", None) or []
        patches = getattr(outputs, "patches", None) or {}
        recovered = getattr(outputs, "recovered", None) or []
        with self.mu:
            for rel, content in files.items():
                self._clear_file(rel)
                if self._output_is_stale(rel, _workspace_content_sha(content), bool(fresh.get(rel))):
                    self.errors[rel] = ERR_STALE_ARTIFACT_OUTPUT
                else:
                    self.files[rel] = content
            for rel, blob in file_blobs.items():
                self._clear_file(rel)
                if self._output_is_stale(rel, blob.sha256, bool(fresh.get(rel))):
                    self.errors[rel] = ERR_STALE_ARTIFACT_OUTPUT
                else:
                    self.blobs[rel] = blob
            for rel, message in file_errors.items():
                self._clear_file(rel)
                self.errors[rel] = message
            for rel in too_large:
                self._clear_file(rel)
                self.too_large[rel] = True
            for dir_name, patch in patches.items():
                self.patches[dir_name] = patch
            self.recovered.extend(recovered)

    def _output_is_stale(self, rel: str, digest: str, fresh: bool) -> bool:
        if fresh:
            self.fresh_outputs[rel] = digest
            return False
        previous = (self.previous_outputs or {}).get(rel) or {}
        return bool(previous.get(digest)) and self.fresh_outputs.get(rel) != digest

    def require_fresh_outputs(self, inv: Any) -> None:
        with self.mu:
            for rel in getattr(inv, "output_files", None) or []:
                if rel not in (self.previous_outputs or {}):
                    continue
                inv.fresh_output_files = list(getattr(inv, "fresh_output_files", None) or []) + [rel]
                digest = self.fresh_outputs.get(rel, "")
                if digest:
                    if getattr(inv, "retained_output_sha256", None) is None:
                        inv.retained_output_sha256 = {}
                    inv.retained_output_sha256[rel] = digest

    def _clear_file(self, rel: str) -> None:
        self.files.pop(rel, None)
        self.blobs.pop(rel, None)
        self.errors.pop(rel, None)
        self.too_large.pop(rel, None)

    def artifact_blob(self, rel: str) -> tuple[ArtifactBlob, bool]:
        with self.mu:
            blob = self.blobs.get(rel)
            if blob is None:
                return ArtifactBlob(), False
            return blob, True

    def take_recovered(self) -> list[str]:
        with self.mu:
            out = list(self.recovered)
            self.recovered = []
            return out

    def read_file(self, rel: str) -> bytes:
        with self.mu:
            too_large = self.too_large.get(rel, False)
            message = self.errors.get(rel, "")
            content = self.files.get(rel)
            inline = content is not None
            blob = self.blobs.get(rel)
        if too_large and not self.transfer:
            raise LegacyOutputTooLargeError()
        if too_large:
            raise OutputTooLargeError()
        if message != "":
            raise ArtifactTransferError(message)
        if inline:
            return (content or "").encode("utf-8")
        if blob is not None and self.open_blob is not None:
            try:
                body = self.open_blob(blob.id)
                if hasattr(body, "__await__"):
                    raise ArtifactTransferError("async artifact reader is not supported")
            except Exception as err:
                raise ArtifactTransferError(str(err)) from err
            try:
                if isinstance(body, bytes):
                    return body
                if isinstance(body, str):
                    return body.encode("utf-8")
                if hasattr(body, "__enter__"):
                    with body as stream:
                        raw = stream.read()
                else:
                    try:
                        raw = body.read()
                    finally:
                        close = getattr(body, "close", None)
                        if callable(close):
                            close()
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
                return bytes(raw)
            except Exception as err:
                raise ArtifactTransferError(str(err)) from err
        raise FileNotFoundError(2, "No such file or directory", rel)

    def repository_patch(self, dir_name: str) -> bytes | None:
        with self.mu:
            patch = self.patches.get(dir_name, "")
        if patch != "":
            return patch.encode("utf-8")
        return None


reported_outputs = ReportedOutputs
reportedOutputs = ReportedOutputs
new_reported_outputs = ReportedOutputs
newReportedOutputs = ReportedOutputs


def recover_node_outputs(outputs: Any, workspace: str, host_local_path: str, node: Any) -> list[str]:
    if _is_reported(outputs):
        return outputs.take_recovered()
    if _is_archived(outputs) and len(getattr(outputs, "baseline", {}) or {}) != 0:
        return []
    return recover_misplaced_artifacts(workspace, host_local_path, node)


def _filepath_clean_slash(value: str) -> str:
    return posixpath.normpath((value or "").replace("\\", "/"))


def recover_misplaced_artifacts(workspace: str, host_local_path: str, node: Any) -> list[str]:
    from hhcortex.domain import constants as domain_constants
    from hhcortex.engine.execution_scope import normalize_execution_scope

    if normalize_execution_scope(getattr(node, "execution_scope", "")) == getattr(
        domain_constants, "ExecutionScopeRepositories", "repositories"
    ):
        return []
    recovered: list[str] = []
    for contract in getattr(node, "artifact_outputs", None) or []:
        clean = _filepath_clean_slash(contract.path)
        if clean == "." or os.path.isabs(clean) or clean.startswith(".."):
            continue
        dest = os.path.join(workspace, *clean.split("/"))
        if os.path.exists(dest):
            continue
        base = posixpath.basename(clean)
        candidates: list[str] = [find_named_file(workspace, base, 4)]
        host = (host_local_path or "").strip()
        if host != "":
            candidates.append(os.path.join(host, *clean.split("/")))
            candidates.append(os.path.join(host, base))
            candidates.append(find_named_file(host, base, 2))
        for src in candidates:
            if src == "" or os.path.abspath(src) == os.path.abspath(dest):
                continue
            try:
                info = os.stat(src)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size > MaxSOPArtifactBytes:
                continue
            try:
                with open(src, "rb") as handle:
                    data = handle.read()
            except OSError:
                continue
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as handle:
                    handle.write(data)
            except OSError:
                continue
            recovered.append(contract.path + " ← " + src)
            remove_untracked_host_leak(host_local_path, src)
            break
    return recovered


def find_named_file(root: str, name: str, max_depth: int) -> str:
    if (root or "").strip() == "" or not name:
        return ""
    base = os.path.abspath(root)
    skip_dirs = {".git", "node_modules", ".agentflow"}
    found = ""

    def walk(directory: str, depth: int) -> bool:
        nonlocal found
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return False
        for entry in entries:
            if found:
                return True
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            path = entry.path
            if is_dir:
                if entry.name in skip_dirs and os.path.abspath(path) != base:
                    continue
                if depth + 1 >= max_depth:
                    continue
                if walk(path, depth + 1):
                    return True
                continue
            if entry.name == name:
                found = path
                return True
        return False

    walk(base, 0)
    return found


def remove_untracked_host_leak(host: str, path: str) -> None:
    host = (host or "").strip()
    if host == "" or path == "":
        return
    try:
        rel = os.path.relpath(path, host)
    except ValueError:
        return
    if rel.startswith("..") or os.path.isabs(rel):
        return
    try:
        proc = subprocess.run(
            ["git", "-C", host, "ls-files", "--error-unmatch", rel],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return
    if proc.returncode != 0:
        try:
            os.remove(path)
        except OSError:
            pass


def artifact_rel_path(repository_dir: str, contract_path: str) -> tuple[str, bool]:
    clean = posixpath.normpath((contract_path or "").strip().replace("\\", "/"))
    if clean == "." or clean == ".." or posixpath.isabs(clean) or clean.startswith("../"):
        return "", False
    directory = (repository_dir or "").strip().replace("\\", "/").strip("/")
    if directory != "":
        return posixpath.join(directory, clean), True
    return clean, True


def artifact_output_files(run: Any, node: Any) -> list[str]:
    from hhcortex.domain import constants as domain_constants
    from hhcortex.domain.run import run_repository_contexts
    from hhcortex.engine.execution_scope import normalize_execution_scope

    targets = [RepositoryContext()]
    if normalize_execution_scope(getattr(node, "execution_scope", "")) == getattr(
        domain_constants, "ExecutionScopeRepositories", "repositories"
    ):
        targets = list(run_repository_contexts(run))
    out: list[str] = []
    for rc in targets:
        for contract in getattr(node, "artifact_outputs", None) or []:
            rel, ok = artifact_rel_path(getattr(rc, "workspace_dir", ""), contract.path)
            if ok:
                out.append(rel)
    return out


def track_replayed_outputs(outputs: Any, run: Any, node: Any) -> Any:
    nr = (getattr(run, "nodes", None) or {}).get(node.id)
    if nr is None or (nr.attempt or 0) < 2 or len(getattr(node, "artifact_outputs", None) or []) == 0:
        return outputs
    paths = artifact_output_files(run, node)
    if _is_archived(outputs):
        from hhcortex.runtime.workspace_artifacts import snapshot_artifact_outputs

        baseline = snapshot_artifact_outputs(outputs.root, paths)
        outputs.baseline = baseline or {}
        return outputs
    if _is_reported(outputs):
        previous: dict[str, dict[str, bool]] = {path: {} for path in paths}
        outputs.previous_outputs = previous
        for artifact in getattr(run, "artifacts", None) or []:
            if (
                artifact.node_id != node.id
                or artifact.attempt >= nr.attempt
                or artifact.name == "repository-patch"
            ):
                continue
            rel, ok = artifact_rel_path(getattr(artifact, "repository_dir", ""), artifact.path)
            if ok and rel in previous:
                digest = artifact.sha256 or _workspace_content_sha(artifact.content or "")
                previous[rel][digest] = True
    return outputs


def runner_artifact_inputs(
    wf: Any, node: Any, run: Any, *stream: bool
) -> tuple[str, list[RunnerInputFile], list[str]]:
    from .artifacts import (
        artifact_input_rel_path,
        select_artifact_inputs,
        write_input_manifest_entry,
    )
    from .legacy_handoff import sop_handoff_inputs
    from .repository_patch import repository_patch_summary

    transfer = bool(stream and stream[0])
    sources, selected, stale = select_artifact_inputs(wf, node, run)
    manifest: list[str] = []
    files: list[RunnerInputFile] = []
    for artifact in selected:
        if artifact.name == "repository-patch":
            if not sources.get(artifact.node_id):
                continue
            manifest.append(
                f"## {artifact.node_id} / repository-patch ({artifact.repository_dir})\n\n"
                "No full diff is stored. The run workspace is the source of truth.\n\n"
                + repository_patch_summary(artifact)
                + "\n\n"
            )
            continue
        rel = artifact_input_rel_path(run, artifact)
        files.append(runner_input_file(artifact, rel, transfer))
        write_input_manifest_entry(manifest, artifact, rel)
    handoff_manifest, handoff_files = sop_handoff_inputs(run, transfer)
    manifest.append(handoff_manifest)
    files.extend(handoff_files)
    return "".join(manifest).strip(), files, stale


def runner_input_file(artifact: Any, rel: str, stream: bool) -> RunnerInputFile:
    if stream:
        return RunnerInputFile(path=rel, artifact_id=artifact.id, sha256=artifact.sha256)
    return RunnerInputFile(path=rel, content=artifact.content)


class NodeOutputsMixin:
    """Mixin for node-output engine methods (helpers are module-level)."""



__all__ = [
    "ERR_ARTIFACT_TRANSFER",
    "ERR_LEGACY_OUTPUT_TOO_LARGE",
    "ERR_OUTPUT_NOT_REGULAR",
    "ERR_OUTPUT_TOO_LARGE",
    "ArchivedWorkspaceOutputs",
    "ArtifactTransferError",
    "LegacyOutputTooLargeError",
    "OutputNotRegularError",
    "OutputTooLargeError",
    "ReportedOutputs",
    "StaleArtifactOutputError",
    "WorkspaceOutputs",
    "archivedWorkspaceOutputs",
    "artifact_output_files",
    "artifact_rel_path",
    "check_artifact_output",
    "collect_output_file",
    "find_named_file",
    "newReportedOutputs",
    "new_reported_outputs",
    "recover_misplaced_artifacts",
    "recover_node_outputs",
    "remove_untracked_host_leak",
    "reportedOutputs",
    "reported_artifact_blob",
    "reported_outputs",
    "runner_artifact_inputs",
    "runner_input_file",
    "track_replayed_outputs",
    "workspaceOutputs",
    "workspace_outputs",
]