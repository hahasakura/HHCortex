"""Artifact collection, handoff input materialization, and freezing."""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import io
import os
import posixpath
import threading
import time
from collections.abc import Callable
from typing import Any

from hhcortex.domain.ids import MaxSOPArtifactBytes
from hhcortex.domain.models import Artifact, RepositoryContext, TelemetryContext, TelemetryEvent
from hhcortex.domain.run import run_artifact_is_stale, run_repository_contexts

from .node_outputs import (
    ERR_ARTIFACT_TRANSFER,
    ERR_LEGACY_OUTPUT_TOO_LARGE,
    ERR_OUTPUT_NOT_REGULAR,
    ERR_OUTPUT_TOO_LARGE,
    ArchivedWorkspaceOutputs,
    ArtifactTransferError,
    LegacyOutputTooLargeError,
    OutputNotRegularError,
    OutputTooLargeError,
    ReportedOutputs,
    WorkspaceOutputs,
    collect_output_file,
    recover_node_outputs,
    track_replayed_outputs,
    workspace_outputs,
)

maxArtifactBytes = 1 << 20
MAX_ARTIFACT_BYTES = maxArtifactBytes

_artifact_seq = 0
_artifact_seq_lock = threading.Lock()


def _next_artifact_seq() -> int:
    global _artifact_seq
    with _artifact_seq_lock:
        _artifact_seq += 1
        return _artifact_seq


def _maybe_await_value(value: Any) -> Any:
    return value


async def _await_maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _encode(content: Any) -> bytes:
    if content is None:
        return b""
    if isinstance(content, bytes):
        return content
    if isinstance(content, bytearray):
        return bytes(content)
    return str(content).encode("utf-8")


def _decode(content: bytes) -> str:
    return content.decode("utf-8", errors="replace")


def _slash_clean(value: str) -> str:
    return posixpath.normpath((value or "").replace("\\", "/"))


def _write_manifest(manifest: Any, text: str) -> None:
    if hasattr(manifest, "write"):
        manifest.write(text)
        return
    if isinstance(manifest, list):
        manifest.append(text)
        return
    raise TypeError(f"unsupported manifest target {type(manifest)!r}")


def _runtime_workspace_artifacts():
    from hhcortex.runtime import workspace_artifacts

    return workspace_artifacts


async def materialize_inputs(
    workspace: str,
    wf: Any,
    node: Any,
    run: Any,
    *open_fns: Callable[[str], Any],
) -> str:
    sources, selected, stale = select_artifact_inputs(wf, node, run)
    runtime_wa = _runtime_workspace_artifacts()
    runtime_wa.remove_artifact_inputs(workspace, stale)
    manifest: list[str] = []
    for artifact in selected:
        if artifact.name == "repository-patch":
            if not sources.get(artifact.node_id):
                continue
            from .repository_patch import (
                apply_repository_patch,
                looks_like_git_diff,
                repository_patch_apply_body,
                repository_patch_summary,
            )
            from .repository_workspace import repository_workspace_path, workspace_has_repo_work

            rc = RepositoryContext(workspace_dir=artifact.repository_dir or "")
            repo_workspace = repository_workspace_path(workspace, rc)
            summary = repository_patch_summary(artifact)
            if await _await_maybe(workspace_has_repo_work(workspace, repo_workspace)):
                manifest.append(
                    f"## {artifact.node_id} / repository-patch ({artifact.repository_dir})\n\n"
                    "Skipped applying; this run already owns the workspace. "
                    "Read the files with git status / git diff.\n\n"
                    + summary
                    + "\n\n"
                )
                continue
            body = repository_patch_apply_body(artifact)
            if looks_like_git_diff(body):
                try:
                    await _await_maybe(apply_repository_patch(repo_workspace, body))
                except Exception as err:
                    raise ValueError(
                        f"apply repository-patch from {artifact.node_id} ({artifact.repository_dir}): {err}"
                    ) from err
                manifest.append(
                    f"## {artifact.node_id} / repository-patch ({artifact.repository_dir})\n\n"
                    f"Applied a legacy unified diff (sha {artifact.sha256}).\n\n" + summary + "\n\n"
                )
                continue
            manifest.append(
                f"## {artifact.node_id} / repository-patch ({artifact.repository_dir})\n\n"
                "No full diff is stored. The run workspace is the source of truth.\n\n" + summary + "\n\n"
            )
            continue
        rel = artifact_input_rel_path(run, artifact)
        try:
            await materialize_one_input(workspace, rel, artifact, open_fns)
        except Exception as err:
            raise ValueError(f"写入交接输入 {rel}：{err}") from err
        write_input_manifest_entry(manifest, artifact, rel)
    from .legacy_handoff import materialize_sop_handoff_inputs

    handoff_manifest, herr = materialize_sop_handoff_inputs(workspace, run)
    if herr is not None:
        raise herr if isinstance(herr, BaseException) else RuntimeError(str(herr))
    manifest.append(handoff_manifest or "")
    return "".join(manifest).strip()


async def materialize_one_input(
    workspace: str, rel: str, artifact: Any, open_fns: tuple[Callable[[str], Any], ...] | list[Any] = ()
) -> None:
    runtime_wa = _runtime_workspace_artifacts()
    if not open_fns:
        runtime_wa.write_artifact_input(workspace, rel, "", io.StringIO(artifact.content or ""))
        return
    body = open_fns[0](artifact.id)
    if inspect.isawaitable(body):
        body = await body
    if isinstance(body, (bytes, bytearray)):
        body = io.BytesIO(bytes(body))
    elif isinstance(body, str):
        body = io.StringIO(body)
    try:
        runtime_wa.write_artifact_input(workspace, rel, artifact.sha256 or "", body)
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            close()


class ArtifactsMixin:
    """Engine methods for artifacts."""

    async def load_handoff_text(self, run: Any, wf: Any, node_id: str) -> None:
        from .legacy_handoff import GROUP_SOP_HANDOFF_NODE

        direct: dict[str, bool] = {}
        for edge in getattr(wf, "edges", None) or []:
            if edge.target == node_id:
                direct[edge.source] = True
        snapshot = getattr(run, "workflow_snapshot", None)
        group_handoff = getattr(snapshot, "group_sop_handoff", None)
        for index, artifact in enumerate(list(getattr(run, "artifacts", None) or [])):
            handoff = group_handoff is not None and artifact.node_id == GROUP_SOP_HANDOFF_NODE
            if not handoff and not (artifact.name == "repository-patch" and direct.get(artifact.node_id)):
                continue
            stored = await self._artifact_by_id(run.id, artifact.id)
            if stored is not None:
                run.artifacts[index].content = stored.content

    async def _artifact_by_id(self, run_id: str, artifact_id: str) -> Any:
        runs = getattr(self.repo, "runs", None)
        fn = getattr(runs, "artifact", None)
        if callable(fn):
            try:
                return await _await_maybe(fn(run_id, artifact_id))
            except TypeError:
                return await _await_maybe(fn(run_id, artifact_id=artifact_id))
        fn = getattr(self.repo, "artifact", None)
        if callable(fn):
            return await _await_maybe(fn(run_id, artifact_id))
        return None

    async def freeze_available_artifacts(
        self,
        run_id: str,
        node: Any,
        attempt: int,
        generation: int,
        workspace: str,
        outputs: Any,
        output: str,
    ) -> list[Artifact]:
        from .node_outcome import should_commit_node_outcome

        current = await self.repo.runs.run_progress(run_id)
        if current is None or not should_commit_node_outcome(
            current, (current.nodes or {}).get(node.id), generation, attempt, False
        ):
            return []
        local_path = ""
        repository = getattr(current, "repository", None)
        if repository is not None:
            local_path = getattr(repository, "local_path", "") or ""
        recovered = recover_node_outputs(outputs, workspace, local_path, node)
        if len(recovered) > 0:
            await self._observe_artifact(
                run_id,
                node.id,
                TelemetryEvent(
                    category="artifact",
                    name="artifact.recovered",
                    phase="progress",
                    message="失败路径收回交付物：" + "；".join(recovered),
                ),
            )
        artifacts, _err = await _collect_artifacts_mode(outputs, current, node, output, True)
        if not artifacts:
            return []
        saved = False

        def mutate(r: Any) -> None:
            nonlocal saved
            if not should_commit_node_outcome(
                r, (r.nodes or {}).get(node.id), generation, attempt, False
            ):
                return
            r.artifacts = list(r.artifacts or []) + list(artifacts)
            saved = True

        update = getattr(self, "update_run_at", None)
        if update is not None:
            updated = await _await_maybe(update(run_id, False, mutate))
        else:
            updated = await self.update_run(run_id, mutate)
        if not updated or not saved:
            return []
        for artifact in artifacts:
            await self._observe_artifact(
                run_id,
                node.id,
                TelemetryEvent(
                    category="artifact",
                    name="artifact.published",
                    phase="finish",
                    message=artifact.name,
                    attributes={
                        "artifactId": artifact.id,
                        "path": artifact.path,
                        "mediaType": artifact.media_type,
                        "size": artifact.size,
                        "sha256": artifact.sha256,
                    },
                ),
            )
        return artifacts

    async def _observe_artifact(self, run_id: str, node_id: str, event: TelemetryEvent) -> None:
        observe = getattr(self, "observe", None)
        if observe is None:
            return
        await _await_maybe(observe(run_id, node_id, event))


def _filepath_clean_contract(value: str) -> str:
    return _slash_clean(value)


def artifact_input_rel_path(run: Any, artifact: Any) -> str:
    from .human_context import extension_for, safe_path_segment
    from .workspace_owner import node_control_key

    segments = [".agentflow", "inputs", safe_path_segment(node_control_key(run, artifact.node_id))]
    if artifact.repository_dir:
        segments.append(safe_path_segment(artifact.repository_dir))
    segments.append(safe_path_segment(artifact.name) + extension_for(artifact.media_type))
    return "/".join(segments)


def write_input_manifest_entry(manifest: Any, artifact: Any, rel: str) -> None:
    content_bytes = len((artifact.content or "").encode("utf-8"))
    size = max(getattr(artifact, "size", 0) or 0, content_bytes)
    _write_manifest(
        manifest,
        f"## {artifact.node_id} / {artifact.name}\n\n"
        f"- path: `{rel}`\n"
        f"- sha256: `{artifact.sha256}`\n"
        f"- bytes: {size}\n\n"
        "Read this file; the body is not inlined in the prompt.\n\n",
    )


def validate_artifact_contracts(workspace: str, run: Any, node: Any) -> None:
    validate_artifact_outputs(workspace_outputs(workspace), run, node)


def validate_artifact_outputs(outputs: Any, run: Any, node: Any) -> None:
    from hhcortex.domain import constants as domain_constants
    from hhcortex.gofmt import go_quote

    from .execution_scope import normalize_execution_scope
    from .node_outputs import check_artifact_output

    contracts = list(getattr(node, "artifact_outputs", None) or [])
    contract_targets = [RepositoryContext()]
    if normalize_execution_scope(getattr(node, "execution_scope", "")) == getattr(
        domain_constants, "ExecutionScopeRepositories", "repositories"
    ):
        contract_targets = list(run_repository_contexts(run))
        if len(contract_targets) == 0 and len(contracts) > 0:
            raise ValueError("逐仓库产物需要 Run 至少绑定一个代码仓库")
    for rc in contract_targets:
        for contract in contracts:
            rel, ok = _artifact_rel_path(rc.workspace_dir, contract.path)
            if contract.name == "" or not ok:
                raise ValueError(
                    f"invalid artifact {go_quote(contract.name)} path {go_quote(contract.path)}"
                )
            if not contract.required:
                continue
            try:
                check_artifact_output(outputs, rel)
            except Exception as err:
                raise ValueError(f"{contract.name} ({rel}): {err}") from err


def _artifact_rel_path(repository_dir: str, contract_path: str) -> tuple[str, bool]:
    from .node_outputs import artifact_rel_path

    return artifact_rel_path(repository_dir, contract_path)


async def collect_artifacts(
    workspace: str, run: Any, node: Any, output: str
) -> list[Artifact]:
    artifacts, _err = await _collect_artifacts_mode(
        workspace_outputs(workspace), run, node, output, False
    )
    return artifacts


async def collect_artifacts_best_effort(
    workspace: str, run: Any, node: Any, output: str
) -> list[Artifact]:
    artifacts, _err = await _collect_artifacts_mode(
        workspace_outputs(workspace), run, node, output, True
    )
    return artifacts


async def collect_artifacts_mode(
    outputs: Any,
    run: Any,
    node: Any,
    output: str,
    best_effort: bool = False,
    warnings: list[Callable[[str], Any]] | tuple[Callable[[str], Any], ...] | None = None,
) -> list[Artifact]:
    artifacts, err = await _collect_artifacts_mode(
        outputs, run, node, output, best_effort, warnings
    )
    if err is not None:
        raise err if isinstance(err, BaseException) else RuntimeError(str(err))
    return artifacts


async def _collect_artifacts_mode(
    outputs: Any,
    run: Any,
    node: Any,
    output: str,
    best_effort: bool = False,
    warnings: Any = None,
) -> tuple[list[Artifact], BaseException | None]:
    from hhcortex.domain import constants as domain_constants
    from hhcortex.gofmt import go_quote

    from .execution_scope import normalize_execution_scope

    warn_fn = warnings[0] if warnings else None

    def warn(message: str) -> None:
        if warn_fn is not None:
            warn_fn(message)

    attempt = 0
    nr = (getattr(run, "nodes", None) or {}).get(node.id)
    if nr is not None:
        attempt = nr.attempt or 0
    contracts = list(getattr(node, "artifact_outputs", None) or [])
    out: list[Artifact] = []
    if len(contracts) == 0 and not best_effort:
        out.append(
            new_artifact(
                run.id,
                node.id,
                attempt,
                "result",
                "result.md",
                "text/markdown",
                bound_artifact_payload(_encode(output)),
            )
        )
    contract_targets = [RepositoryContext()]
    if normalize_execution_scope(getattr(node, "execution_scope", "")) == getattr(
        domain_constants, "ExecutionScopeRepositories", "repositories"
    ):
        contract_targets = list(run_repository_contexts(run))
        if len(contract_targets) == 0 and len(contracts) > 0 and not best_effort:
            return [], ValueError("逐仓库产物需要 Run 至少绑定一个代码仓库")
    for rc in contract_targets:
        for contract in contracts:
            rel, ok = _artifact_rel_path(rc.workspace_dir, contract.path)
            if contract.name == "" or not ok:
                if best_effort:
                    continue
                return [], ValueError(
                    f"invalid artifact {go_quote(contract.name)} path {go_quote(contract.path)}"
                )
            media_type = contract.media_type or infer_artifact_media_type(contract.path)
            artifact = new_artifact(
                run.id,
                node.id,
                attempt,
                contract.name,
                _filepath_clean_contract(contract.path),
                media_type,
                b"",
            )
            try:
                content, blob = await _await_maybe(collect_output_file(outputs, rel, artifact.id))
            except Exception as err:
                if best_effort or not contract.required:
                    if not best_effort and not isinstance(err, FileNotFoundError):
                        warn(f"跳过可选产物 {contract.name}（{rel}）：{err}")
                    continue
                return [], ValueError(f"{contract.name} ({rel}): {err}")
            if blob is not None and blob.id != "":
                artifact.blob_id = blob.id
                artifact.size = blob.size
                artifact.sha256 = blob.sha256
            else:
                set_artifact_body(artifact, content)
            artifact.repository_dir = rc.workspace_dir or ""
            out.append(artifact)
    patch_targets = list(run_repository_contexts(run))
    if len(patch_targets) == 0:
        patch_targets = [RepositoryContext()]
    for rc in patch_targets:
        try:
            patch = await _await_maybe(outputs.repository_patch(rc.workspace_dir))
        except Exception as err:
            warn(f"跳过仓库变更清单 {rc.workspace_dir}：{err}")
            continue
        patch_bytes = _encode(patch)
        if len(patch_bytes) == 0:
            continue
        if len(patch_bytes) > MaxSOPArtifactBytes:
            warn(
                f"跳过超大仓库变更清单 {rc.workspace_dir}（{len(patch_bytes)} 字节，"
                f"超过 {MaxSOPArtifactBytes} 字节上限）"
            )
            continue
        name = "repository.patch"
        if rc.workspace_dir != "":
            name = f"repository-{rc.workspace_dir}.patch"
        artifact = new_artifact(
            run.id, node.id, attempt, "repository-patch", name, "text/plain", patch_bytes
        )
        artifact.repository_dir = rc.workspace_dir or ""
        out.append(artifact)
    if len(out) == 0:
        if best_effort:
            return [], None
        out.append(
            new_artifact(
                run.id,
                node.id,
                attempt,
                "result",
                "result.md",
                "text/markdown",
                bound_artifact_payload(_encode(output)),
            )
        )
    return out, None


def bound_artifact_payload(body: bytes | str) -> bytes:
    data = _encode(body)
    if len(data) <= MaxSOPArtifactBytes:
        return data
    notice = "\n\n... [truncated: exceeded 20 MiB artifact limit]\n"
    notice_bytes = notice.encode("utf-8")
    limit = MaxSOPArtifactBytes - len(notice_bytes)
    limit = max(limit, 0)
    return data[:limit] + notice_bytes


def reported_artifact_blob(outputs: Any, rel: str) -> tuple[Any, bool]:
    from .node_outputs import reported_artifact_blob as _reported

    return _reported(outputs, rel)


def required_node_artifacts(wf: Any, node: Any, artifacts: list[Artifact]) -> list[Artifact]:
    from .workflow_routing import routing_artifact_names

    required = dict(routing_artifact_names(wf, node.id))
    for contract in getattr(node, "artifact_outputs", None) or []:
        if contract.required:
            required[contract.name] = True
    return [artifact for artifact in artifacts if required.get(artifact.name)]


def latest_input_artifacts(
    artifacts: list[Artifact], direct: dict[str, bool], prior: set[str] | dict[str, bool]
) -> list[Artifact]:
    best: dict[tuple[str, str, str, str], Artifact] = {}
    for artifact in artifacts:
        if not include_artifact(direct, prior, artifact):
            continue
        key = (artifact.node_id, artifact.repository_dir or "", artifact.name, artifact.path)
        prev = best.get(key)
        if prev is None or artifact.attempt > prev.attempt or (
            artifact.attempt == prev.attempt and _created_after(artifact.created_at, prev.created_at)
        ):
            best[key] = artifact
    out = list(best.values())
    out.sort(key=lambda a: (a.node_id, a.repository_dir or "", a.name))
    return out


def _created_after(a: Any, b: Any) -> bool:
    if a is None:
        return False
    if b is None:
        return True
    try:
        if getattr(a, "tzinfo", None) is None:
            a = a.replace(tzinfo=dt.UTC)
        if getattr(b, "tzinfo", None) is None:
            b = b.replace(tzinfo=dt.UTC)
        return a > b
    except Exception:
        return False


def currentNodeArtifacts(run: Any) -> list[Artifact]:
    active: list[Artifact] = []
    for artifact in getattr(run, "artifacts", None) or []:
        node = (getattr(run, "nodes", None) or {}).get(artifact.node_id)
        if node is not None and node.status != "succeeded":
            continue
        if not run_artifact_is_stale(run, artifact):
            active.append(artifact)
    return active


current_node_artifacts = currentNodeArtifacts


def select_artifact_inputs(
    wf: Any, node: Any, run: Any
) -> tuple[dict[str, bool], list[Artifact], list[str]]:
    from .workflow_graph import ancestors

    direct: dict[str, bool] = {}
    for edge in getattr(wf, "edges", None) or []:
        if edge.target == node.id:
            direct[edge.source] = True
    prior = ancestors(wf, node.id)
    selected = latest_input_artifacts(currentNodeArtifacts(run), direct, prior)
    paths: dict[str, bool] = {}
    for artifact in selected:
        paths[artifact_input_rel_path(run, artifact)] = True
    stale: list[str] = []
    for artifact in getattr(run, "artifacts", None) or []:
        if artifact.name == "repository-patch" or not run_artifact_is_stale(run, artifact):
            continue
        if artifact.node_id != node.id and not include_artifact(direct, prior, artifact):
            continue
        rel = artifact_input_rel_path(run, artifact)
        if not paths.get(rel):
            stale.append(rel)
            paths[rel] = True
    stale.sort()
    return direct, selected, stale


def include_artifact(direct: dict[str, bool], prior: set[str] | dict[str, bool], artifact: Any) -> bool:
    if direct.get(artifact.node_id):
        return True
    in_prior = artifact.node_id in prior
    return in_prior and artifact.name != "repository-patch"


def artifact_prompt_body(artifact: Any) -> str:
    if artifact.name == "repository-patch":
        from .repository_patch import repository_patch_summary

        return repository_patch_summary(artifact)
    return artifact.content


def new_artifact(
    run_id: str,
    node_id: str,
    attempt: int,
    name: str,
    path: str,
    media_type: str,
    content: Any,
) -> Artifact:
    now = dt.datetime.now(dt.UTC)
    artifact = Artifact(
        id=f"artifact-{time.time_ns()}-{_next_artifact_seq()}",
        run_id=run_id,
        node_id=node_id,
        attempt=attempt,
        name=name,
        path=path,
        media_type=media_type,
        created_at=now,
    )
    set_artifact_body(artifact, content)
    return artifact


def set_artifact_body(art: Artifact, content: Any) -> None:
    data = _encode(content)
    art.size = len(data)
    art.sha256 = hashlib.sha256(data).hexdigest()
    art.content = _decode(data)


def infer_artifact_media_type(rel_path: str) -> str:
    ext = os.path.splitext((rel_path or "").strip())[1].lower()
    if ext in (".html", ".htm"):
        return "text/html"
    if ext == ".json":
        return "application/json"
    if ext == ".svg":
        return "image/svg+xml"
    return "text/markdown"


def append_artifact(
    run: Any,
    node_id: str,
    attempt: int,
    name: str,
    path: str,
    media_type: str,
    content: Any,
) -> None:
    run.artifacts = list(run.artifacts or []) + [
        new_artifact(run.id, node_id, attempt, name, path, media_type, content)
    ]


materializeInputs = materialize_inputs
materializeOneInput = materialize_one_input
artifactInputRelPath = artifact_input_rel_path
writeInputManifestEntry = write_input_manifest_entry
validateArtifactContracts = validate_artifact_contracts
validateArtifactOutputs = validate_artifact_outputs
collectArtifacts = collect_artifacts
collectArtifactsBestEffort = collect_artifacts_best_effort
collectArtifactsMode = collect_artifacts_mode
boundArtifactPayload = bound_artifact_payload
reportedArtifactBlob = reported_artifact_blob
requiredNodeArtifacts = required_node_artifacts
latestInputArtifacts = latest_input_artifacts
selectArtifactInputs = select_artifact_inputs
includeArtifact = include_artifact
artifactPromptBody = artifact_prompt_body
newArtifact = new_artifact
setArtifactBody = set_artifact_body
inferArtifactMediaType = infer_artifact_media_type
appendArtifact = append_artifact

__all__ = [
    "ERR_ARTIFACT_TRANSFER",
    "ERR_LEGACY_OUTPUT_TOO_LARGE",
    "ERR_OUTPUT_NOT_REGULAR",
    "ERR_OUTPUT_TOO_LARGE",
    "MAX_ARTIFACT_BYTES",
    "ArchivedWorkspaceOutputs",
    "ArtifactTransferError",
    "ArtifactsMixin",
    "LegacyOutputTooLargeError",
    "OutputNotRegularError",
    "OutputTooLargeError",
    "ReportedOutputs",
    "WorkspaceOutputs",
    "appendArtifact",
    "append_artifact",
    "artifactInputRelPath",
    "artifactPromptBody",
    "artifact_input_rel_path",
    "artifact_prompt_body",
    "boundArtifactPayload",
    "bound_artifact_payload",
    "collectArtifacts",
    "collectArtifactsBestEffort",
    "collectArtifactsMode",
    "collect_artifacts",
    "collect_artifacts_best_effort",
    "collect_artifacts_mode",
    "currentNodeArtifacts",
    "current_node_artifacts",
    "includeArtifact",
    "include_artifact",
    "inferArtifactMediaType",
    "infer_artifact_media_type",
    "latestInputArtifacts",
    "latest_input_artifacts",
    "materializeInputs",
    "materializeOneInput",
    "materialize_inputs",
    "materialize_one_input",
    "maxArtifactBytes",
    "newArtifact",
    "new_artifact",
    "reportedArtifactBlob",
    "reported_artifact_blob",
    "requiredNodeArtifacts",
    "required_node_artifacts",
    "selectArtifactInputs",
    "select_artifact_inputs",
    "setArtifactBody",
    "set_artifact_body",
    "track_replayed_outputs",
    "validateArtifactContracts",
    "validateArtifactOutputs",
    "validate_artifact_contracts",
    "validate_artifact_outputs",
    "workspace_outputs",
    "writeInputManifestEntry",
    "write_input_manifest_entry",
]

_ = (TelemetryContext, ArtifactTransferError, _maybe_await_value, _filepath_clean_contract)