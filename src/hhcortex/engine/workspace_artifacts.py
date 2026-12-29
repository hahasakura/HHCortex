"""Archived workspace artifact restoration and runner inputs."""

from __future__ import annotations

import io
import json
import posixpath
from typing import Any

from hhcortex.domain.constants import (
    ExecutionScopeRepositories,
    MaxInlineRunnerArtifactBytes,
    RunnerWorkspaceOperationArtifacts,
)
from hhcortex.domain.models import (
    Artifact,
    RepositoryContext,
    RunnerInputFile,
    RunnerWorkspaceRequest,
    WorkspaceArtifactFile,
)

from ._common import (
    ensure_utc,
    maybe_await,
    repo_call,
    run_repositories,
)
from .prompt import current_node_artifacts
from .workflow_graph import descendants

_SYNTHETIC_RESULT_NAME = "result"
_SYNTHETIC_RESULT_PATH = "result.md"


def artifact_rel_path(repository_dir: str, contract_path: str) -> tuple[str, bool]:
    """Return workspace-relative path for a contract output, or false if unsafe."""
    raw = (contract_path or "").strip().replace("\\", "/")
    clean = posixpath.normpath(raw) if raw else "."
    if clean == "." or clean == ".." or clean.startswith("/") or clean.startswith("../"):
        return "", False
    dir_part = (repository_dir or "").strip().replace("\\", "/").strip("/")
    if dir_part:
        return posixpath.normpath(posixpath.join(dir_part, clean)), True
    return clean, True


def artifact_output_files(run: Any, node: Any) -> list[str]:
    """List every workspace-relative path the node's contracts resolve to."""
    scope = getattr(node, "execution_scope", "") or ""
    if not scope:
        try:
            from .execution_scope import normalize_execution_scope

            scope = normalize_execution_scope(scope)
        except Exception:
            scope = ""
    if scope == ExecutionScopeRepositories:
        targets = run_repositories(run)
    else:
        targets = [RepositoryContext()]
    out: list[str] = []
    for rc in targets:
        workspace_dir = getattr(rc, "workspace_dir", "") or ""
        for contract in getattr(node, "artifact_outputs", None) or []:
            rel, ok = artifact_rel_path(workspace_dir, getattr(contract, "path", "") or "")
            if ok:
                out.append(rel)
    return out


def runner_input_file(artifact: Artifact, rel: str, stream: bool) -> RunnerInputFile:
    if stream:
        return RunnerInputFile(
            path=rel,
            artifact_id=getattr(artifact, "id", "") or "",
            sha256=getattr(artifact, "sha256", "") or "",
        )
    return RunnerInputFile(path=rel, content=getattr(artifact, "content", "") or "")


def has_hidden_path_segment(rel: str) -> bool:
    """Report whether any slash segment starts with '.'."""
    return any(part.startswith(".") for part in (rel or "").split("/"))


def _created_key(value: Any) -> float:
    value = ensure_utc(value)
    if value is None:
        return 0.0
    try:
        return float(value.timestamp())
    except Exception:
        return 0.0


def _artifact_is_newer(candidate: Artifact, current: Artifact) -> bool:
    candidate_at = _created_key(getattr(candidate, "created_at", None))
    current_at = _created_key(getattr(current, "created_at", None))
    if candidate_at != current_at:
        return candidate_at > current_at
    candidate_attempt = int(getattr(candidate, "attempt", 0) or 0)
    current_attempt = int(getattr(current, "attempt", 0) or 0)
    if candidate_attempt != current_attempt:
        return candidate_attempt > current_attempt
    return str(getattr(candidate, "id", "") or "") > str(getattr(current, "id", "") or "")


def archived_workspace_artifacts(run: Any, executing_node: str) -> dict[str, Artifact]:
    """Choose the newest archived artifact per physical workspace path."""
    excluded: set[str] = set()
    if executing_node:
        snapshot = getattr(run, "workflow_snapshot", None)
        if snapshot is not None:
            excluded = set(descendants(snapshot, executing_node))
        excluded.add(executing_node)
    synthetic_results: dict[str, bool] = {}
    snapshot = getattr(run, "workflow_snapshot", None)
    snapshot_nodes = list(getattr(snapshot, "nodes", None) or []) if snapshot is not None else []
    for node in snapshot_nodes:
        outputs = getattr(node, "artifact_outputs", None) or []
        synthetic_results[getattr(node, "id", "") or ""] = len(outputs) == 0
    excluded_paths: set[str] = set()
    for node in snapshot_nodes:
        node_id = getattr(node, "id", "") or ""
        if node_id not in excluded:
            continue
        for path in artifact_output_files(run, node):
            excluded_paths.add(path)
    collaboration_mode = getattr(snapshot, "collaboration_mode", "") or ""
    run_nodes = getattr(run, "nodes", None) or {}
    latest: dict[str, Artifact] = {}
    for artifact in current_node_artifacts(run):
        node_id = getattr(artifact, "node_id", "") or ""
        name = getattr(artifact, "name", "") or ""
        path = getattr(artifact, "path", "") or ""
        if name == "repository-patch" or node_id in excluded:
            continue
        if (
            synthetic_results.get(node_id)
            and name == _SYNTHETIC_RESULT_NAME
            and path == _SYNTHETIC_RESULT_PATH
        ):
            continue
        if executing_node and collaboration_mode != "group":
            node_run = run_nodes.get(node_id)
            if node_run is None or (getattr(node_run, "status", "") or "") != "succeeded":
                continue
        rel, valid = artifact_rel_path(
            getattr(artifact, "repository_dir", "") or "", path
        )
        if not valid:
            continue
        if rel in excluded_paths:
            continue
        if rel == "." or rel.startswith("/") or rel == ".." or rel.startswith("../"):
            continue
        if has_hidden_path_segment(rel):
            continue
        old = latest.get(rel)
        if old is None or _artifact_is_newer(artifact, old):
            latest[rel] = artifact
    return latest


def archived_workspace_paths(artifacts: dict[str, Artifact]) -> list[str]:
    return sorted(artifacts.keys())


def _workspace_content_sha(content: str) -> str:
    try:
        from hhcortex.runtime.workspace_edit import workspace_content_sha

        return workspace_content_sha(content)
    except Exception:
        try:
            from hhcortex.runtime.workspace_artifacts import workspace_content_sha

            return workspace_content_sha(content)
        except Exception:
            import hashlib

            return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def archived_workspace_files(run: Any, executing_node: str) -> list[WorkspaceArtifactFile]:
    latest = archived_workspace_artifacts(run, executing_node)
    files: list[WorkspaceArtifactFile] = []
    for path in archived_workspace_paths(latest):
        artifact = latest[path]
        content = getattr(artifact, "content", "") or ""
        try:
            raw = content.encode("utf-8")
        except UnicodeEncodeError:
            continue
        if len(raw) > MaxInlineRunnerArtifactBytes or "\x00" in content:
            continue
        sha = getattr(artifact, "sha256", "") or ""
        if sha == "":
            sha = _workspace_content_sha(content)
        files.append(WorkspaceArtifactFile(path=path, content=content, sha256=sha))
    return files


def _payload_data(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        if not payload.strip():
            return {}
        data = json.loads(payload)
        return data if isinstance(data, dict) else {}
    to_wire = getattr(payload, "to_wire", None)
    if callable(to_wire):
        data = to_wire()
        return data if isinstance(data, dict) else {}
    return dict(payload) if isinstance(payload, dict) else {}


async def _unwrap_response(result: Any) -> tuple[Any, BaseException | None]:
    if isinstance(result, tuple) and len(result) == 2:
        response, error = result
        if error is not None:
            if isinstance(error, BaseException):
                return response, error
            return response, RuntimeError(str(error))
        return response, None
    return result, None


class WorkspaceArtifactsMixin:
    """Engine methods for workspace artifacts."""

    async def has_saved_workspace(self, run: Any) -> bool:
        from .workspace_owner import workspace_run_id

        meta = await repo_call(
            self.repo, "workspace_checkpoint", workspace_run_id(run), domain="runs"
        )
        return meta is not None and getattr(meta, "saved_at", None) is not None

    async def restore_local_archived_outputs(
        self, ctx: Any, workspace: str, run: Any, node_id: str
    ) -> None:
        if await maybe_await(self.has_saved_workspace(run)):
            return
        artifacts = archived_workspace_artifacts(run, node_id)
        for path in archived_workspace_paths(artifacts):
            artifact = artifacts[path]
            try:
                _stored, body = await repo_call(
                    self.repo,
                    "open_artifact_content",
                    run.id,
                    artifact.id,
                    domain="runs",
                )
                if isinstance(body, (bytes, bytearray)):
                    body_bytes = bytes(body)

                    def source(data: bytes = body_bytes) -> Any:
                        return io.BytesIO(data)

                elif isinstance(body, str):

                    def source(data: str = body) -> Any:  # type: ignore[misc]
                        return io.BytesIO(data.encode("utf-8"))

                elif body is None:

                    def source() -> Any:
                        return io.BytesIO(b"")

                else:

                    def source(stream: Any = body) -> Any:
                        return stream

                from hhcortex.runtime.workspace_artifacts import (
                    restore_missing_workspace_artifact,
                )

                await maybe_await(
                    restore_missing_workspace_artifact(
                        workspace, path, getattr(artifact, "sha256", "") or "", source
                    )
                )
            except Exception as err:
                raise RuntimeError(f"{path}: {err}") from err
        return

    async def restore_archived_workspace_files(self, ctx: Any, run: Any) -> list[str] | None:
        return await self.restore_workspace_files(ctx, run, archived_workspace_files(run, ""))

    async def restore_workspace_files(
        self, ctx: Any, run: Any, files: list[WorkspaceArtifactFile]
    ) -> list[str] | None:
        if not files:
            return None
        runner_id = await maybe_await(self.default_execution_runner(run))
        foreign = await maybe_await(self.foreign_workspace_bind(run))
        if runner_id or foreign:
            request = RunnerWorkspaceRequest(
                run_id=getattr(run, "id", "") or "",
                run_status=getattr(run, "status", "") or "",
                run_kind=getattr(run, "kind", "") or "",
                workspace_layout=getattr(
                    getattr(run, "execution_context", None),
                    "runner_workspace_layout",
                    "",
                )
                or "",
                operation=RunnerWorkspaceOperationArtifacts,
                artifact_files=list(files),
            )
            result, err = await _unwrap_response(
                await maybe_await(self.request_workspace_checkpoint(ctx, run, request))
            )
            if err is not None:
                raise err
            error_text = getattr(result, "error", "") or ""
            if error_text:
                from .workspace_busy import runner_workspace_busy

                if runner_workspace_busy(result):
                    return None
                raise RuntimeError(
                    f"补回归档产物失败（执行机器需支持 restore_artifacts）：{error_text}"
                )
            report = _payload_data(getattr(result, "payload", None))
            restored = report.get("restoredArtifacts") or []
            if restored is None:
                return None
            return list(restored)
        root, reason = await maybe_await(self.local_run_workspace(run))
        if isinstance(root, tuple) and len(root) == 2:
            root, reason = root
        if reason:
            raise RuntimeError(str(reason))
        from hhcortex.runtime.workspace_artifacts import restore_missing_workspace_artifacts

        return await maybe_await(restore_missing_workspace_artifacts(root, files))

    async def legacy_archived_workspace_files(
        self, run: Any, node_id: str
    ) -> list[WorkspaceArtifactFile] | None:
        if await maybe_await(self.has_saved_workspace(run)):
            return None
        return archived_workspace_files(run, node_id)

    async def runner_archived_inputs(self, run: Any, node_id: str) -> list[RunnerInputFile] | None:
        if await maybe_await(self.has_saved_workspace(run)):
            return None
        artifacts = archived_workspace_artifacts(run, node_id)
        files: list[RunnerInputFile] = []
        for path in archived_workspace_paths(artifacts):
            file = runner_input_file(artifacts[path], path, True)
            file.restore = True
            files.append(file)
        return files


__all__ = [
    "WorkspaceArtifactsMixin",
    "archived_workspace_artifacts",
    "archived_workspace_files",
    "archived_workspace_paths",
    "artifact_output_files",
    "artifact_rel_path",
    "has_hidden_path_segment",
    "runner_input_file",
]