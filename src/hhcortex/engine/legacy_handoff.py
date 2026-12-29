"""Read-only compatibility for archived group SOP handoff inputs."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import posixpath
import stat
from dataclasses import dataclass, field

from hhcortex.domain.constants import RunnerVersionArtifactTransfer
from hhcortex.domain.models import Artifact, Run, RunnerInputFile, RunnerTask
from hhcortex.runtime.materialize import ensure_control_directory
from hhcortex.runtime.workspace_artifacts import WORKSPACE_CHECKPOINT_MAX_BYTES
from hhcortex.runtime.workspace_edit import workspace_content_sha

from .issue_assets import MAX_ARTIFACT_BYTES, safe_path_segment

GROUP_SOP_HANDOFF_NODE = "group-handoff"
SOP_HANDOFF_TRANSCRIPT_FORMAT = "agentflow.sop-handoff.transcript/v1"
_SOP_HANDOFF_PAYLOAD_LIMIT = (8 << 20) - (4 << 10)


@dataclass
class SOPHandoffTranscriptPart:
    name: str = ""
    path: str = ""
    input_path: str = ""
    sha256: str = ""


@dataclass
class SOPHandoffTranscriptManifest:
    format: str = ""
    bytes: int = 0
    sha256: str = ""
    parts: list[SOPHandoffTranscriptPart] = field(default_factory=list)

    @classmethod
    def parse(cls, raw: str | bytes) -> SOPHandoffTranscriptManifest:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("cannot unmarshal value into manifest")
        parts: list[SOPHandoffTranscriptPart] = []
        raw_parts = data.get("parts") or []
        if not isinstance(raw_parts, list):
            raise ValueError("cannot unmarshal parts into manifest")
        for item in raw_parts:
            if not isinstance(item, dict):
                raise ValueError("cannot unmarshal part into manifest")
            parts.append(
                SOPHandoffTranscriptPart(
                    name=str(item.get("name") or ""),
                    path=str(item.get("path") or ""),
                    input_path=str(item.get("inputPath") or ""),
                    sha256=str(item.get("sha256") or ""),
                )
            )
        return cls(
            format=str(data.get("format") or ""),
            bytes=int(data.get("bytes") or 0),
            sha256=str(data.get("sha256") or ""),
            parts=parts,
        )


def _content_bytes(artifact: Artifact) -> bytes:
    content = artifact.content
    if isinstance(content, bytes):
        return content
    return (content or "").encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sop_handoff_input_path(ref, name: str) -> str:
    ext = ".md"
    if name == "sop-handoff-conversation":
        ext = ".json"
    elif name.startswith("sop-handoff-conversation-part-"):
        ext = ".txt"
    return (
        ".agentflow/inputs/group-handoff/"
        + safe_path_segment(ref.id)
        + "-"
        + safe_path_segment(name)
        + ext
    )


def archived_sop_handoff_artifacts(run: Run) -> list[Artifact]:
    snapshot = run.workflow_snapshot
    ref = getattr(snapshot, "group_sop_handoff", None) if snapshot is not None else None
    if ref is None:
        return []
    selected: list[Artifact] = []
    expected_items = (
        (ref.summary_artifact_id, ref.summary_path, "sop-handoff"),
        (ref.transcript_artifact_id, ref.transcript_path, "sop-handoff-conversation"),
    )
    for expected_id, expected_path, expected_name in expected_items:
        found = False
        for artifact in run.artifacts or []:
            content = _content_bytes(artifact)
            if (
                artifact.id == expected_id
                and artifact.path == expected_path
                and artifact.name == expected_name
                and artifact.node_id == GROUP_SOP_HANDOFF_NODE
                and artifact.sha256 == workspace_content_sha(content)
            ):
                selected.append(artifact)
                found = True
                break
        if not found:
            raise ValueError("自由协作交接归档缺失或校验失败，不能启动 LOOP")
    try:
        manifest = SOPHandoffTranscriptManifest.parse(selected[1].content or "")
    except Exception as exc:
        raise ValueError("自由协作交接归档格式无效") from exc
    if manifest.format == "":
        return selected
    if (
        manifest.format != SOP_HANDOFF_TRANSCRIPT_FORMAT
        or len(manifest.parts) < 2
        or len(manifest.parts) > 16
        or manifest.bytes > WORKSPACE_CHECKPOINT_MAX_BYTES
    ):
        raise ValueError("自由协作交接归档清单无效")
    parent = posixpath.dirname((ref.transcript_path or "").replace("\\", "/"))
    for i, part in enumerate(manifest.parts):
        expected_name = f"sop-handoff-conversation-part-{i + 1:03d}"
        expected_part_path = posixpath.join(parent, f"conversation.part-{i + 1:03d}.txt")
        if (
            part.name != expected_name
            or part.path != expected_part_path
            or part.input_path != sop_handoff_input_path(ref, part.name)
        ):
            raise ValueError("自由协作交接归档分片路径无效")
        found = False
        for artifact in run.artifacts or []:
            content = _content_bytes(artifact)
            if (
                artifact.name == part.name
                and artifact.path == part.path
                and artifact.node_id == GROUP_SOP_HANDOFF_NODE
                and artifact.sha256 == part.sha256
                and artifact.sha256 == workspace_content_sha(content)
                and len(content) <= MAX_ARTIFACT_BYTES
            ):
                selected.append(artifact)
                found = True
                break
        if not found:
            raise ValueError("自由协作交接归档分片缺失或校验失败")
    read_sop_handoff_transcript(selected)
    return selected


def read_sop_handoff_transcript(artifacts: list[Artifact]) -> bytes:
    if len(artifacts) < 2:
        raise ValueError("自由协作交接归档不完整")
    root = _content_bytes(artifacts[1])
    try:
        manifest = SOPHandoffTranscriptManifest.parse(root)
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    if manifest.format == "":
        return root
    if (
        manifest.format != SOP_HANDOFF_TRANSCRIPT_FORMAT
        or len(artifacts) != len(manifest.parts) + 2
        or manifest.bytes < 0
        or manifest.bytes > WORKSPACE_CHECKPOINT_MAX_BYTES
    ):
        raise ValueError("自由协作交接归档清单无效")
    full = bytearray()
    for part in artifacts[2:]:
        data = _content_bytes(part)
        if len(full) + len(data) > WORKSPACE_CHECKPOINT_MAX_BYTES:
            raise ValueError("自由协作交接归档过大")
        full.extend(data)
    if len(full) != manifest.bytes or workspace_content_sha(bytes(full)) != manifest.sha256:
        raise ValueError("自由协作交接完整归档校验失败")
    return bytes(full)


def _runner_input_file(artifact: Artifact, rel: str, stream: bool) -> RunnerInputFile:
    from .node_outputs import runner_input_file

    return runner_input_file(artifact, rel, stream)


def _write_input_manifest_entry(parts: list[str], artifact: Artifact, rel: str) -> None:
    from .artifacts import write_input_manifest_entry

    parts.append(write_input_manifest_entry(artifact, rel))


def sop_handoff_inputs(run: Run, stream: bool = False) -> tuple[str, list[RunnerInputFile]]:
    snapshot = run.workflow_snapshot
    ref = getattr(snapshot, "group_sop_handoff", None) if snapshot is not None else None
    if ref is None or (getattr(snapshot, "collaboration_mode", "") or "") == "group":
        return "", []
    manifest_parts: list[str] = []
    files: list[RunnerInputFile] = []
    try:
        artifacts = archived_sop_handoff_artifacts(run)
    except Exception:
        return "", []
    for artifact in artifacts:
        input_path = sop_handoff_input_path(ref, artifact.name)
        files.append(_runner_input_file(artifact, input_path, stream))
        _write_input_manifest_entry(manifest_parts, artifact, input_path)
    return "".join(manifest_parts), files


def validate_sop_handoff_artifacts(run: Run) -> BaseException | None:
    snapshot = run.workflow_snapshot
    ref = getattr(snapshot, "group_sop_handoff", None) if snapshot is not None else None
    if ref is None or (getattr(snapshot, "collaboration_mode", "") or "") == "group":
        return None
    try:
        archived_sop_handoff_artifacts(run)
    except Exception as exc:
        return exc
    return None


def materialize_sop_handoff_inputs(workspace: str, run: Run) -> tuple[str, BaseException | None]:
    error = validate_sop_handoff_artifacts(run)
    if error is not None:
        return "", error
    manifest, files = sop_handoff_inputs(run)
    if not files:
        return "", None
    try:
        directory = ensure_control_directory(workspace, "inputs", GROUP_SOP_HANDOFF_NODE)
        for f in files:
            target = os.path.join(directory, posixpath.basename((f.path or "").replace("\\", "/")))
            try:
                info = os.lstat(target)
            except FileNotFoundError:
                info = None
            if info is not None:
                if not stat.S_ISREG(info.st_mode):
                    return "", ValueError(f"交接输入不是普通文件：{f.path}")
                os.chmod(target, 0o600)
            data = f.content or ""
            if isinstance(data, str):
                data = data.encode("utf-8")
            with open(target, "wb") as handle:
                handle.write(data)
            os.chmod(target, 0o444)
    except Exception as exc:
        return "", exc
    return manifest, None


def inherit_sop_handoff(parent: Run, child: Run) -> BaseException | None:
    snapshot = parent.workflow_snapshot
    ref = getattr(snapshot, "group_sop_handoff", None) if snapshot is not None else None
    if ref is None:
        return None
    if parent.execution_context.project_id != child.execution_context.project_id:
        return ValueError("交接上下文不能跨项目继承")
    error = validate_sop_handoff_artifacts(parent)
    if error is not None:
        return error
    try:
        selected = archived_sop_handoff_artifacts(parent)
    except Exception as exc:
        return exc
    from .artifacts import new_artifact

    copy = dataclasses.replace(ref)
    for artifact in selected:
        cloned = new_artifact(
            child.id,
            GROUP_SOP_HANDOFF_NODE,
            0,
            artifact.name,
            artifact.path,
            artifact.media_type,
            _content_bytes(artifact),
        )
        child.artifacts.append(cloned)
        if artifact.id == ref.summary_artifact_id:
            copy.summary_artifact_id = cloned.id
        if artifact.id == ref.transcript_artifact_id:
            copy.transcript_artifact_id = cloned.id
    child.workflow_snapshot.group_sop_handoff = copy
    return None


def _task_payload(task: RunnerTask) -> bytes:
    return json.dumps(
        {"task": task.to_wire()},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def validate_sop_handoff_runner_payload(run: Run, task: RunnerTask) -> BaseException | None:
    snapshot = run.workflow_snapshot
    if snapshot is None or getattr(snapshot, "group_sop_handoff", None) is None:
        return None
    try:
        payload = _task_payload(task)
    except Exception as exc:
        return exc
    if len(payload) > _SOP_HANDOFF_PAYLOAD_LIMIT:
        return ValueError(
            "完整交接输入超出执行机器的 8 MiB 任务响应上限；原始归档完整保留，未截断，请查看交接摘要与归档后调整继续任务"
        )
    return None


def validate_runner_artifact_payload(run: Run, task: RunnerTask) -> BaseException | None:
    invocation = task.invocation
    if invocation is None or invocation.artifact_transfer:
        return None
    error = validate_sop_handoff_runner_payload(run, task)
    if error is not None:
        return error
    if not invocation.inputs and not invocation.archived_files:
        return None
    try:
        payload = _task_payload(task)
    except Exception as exc:
        return exc
    if len(payload) > _SOP_HANDOFF_PAYLOAD_LIMIT:
        return ValueError(
            "交接输入超出旧版执行机器的任务响应上限，归档已保留。"
            f"请将执行机器升级到 {RunnerVersionArtifactTransfer}"
        )
    return None


class LegacyHandoffMixin:
    """Mixin for legacy-handoff engine methods (helpers are module-level)."""



__all__ = [
    "GROUP_SOP_HANDOFF_NODE",
    "SOP_HANDOFF_TRANSCRIPT_FORMAT",
    "SOPHandoffTranscriptManifest",
    "SOPHandoffTranscriptPart",
    "archived_sop_handoff_artifacts",
    "inherit_sop_handoff",
    "materialize_sop_handoff_inputs",
    "read_sop_handoff_transcript",
    "sop_handoff_input_path",
    "sop_handoff_inputs",
    "validate_runner_artifact_payload",
    "validate_sop_handoff_artifacts",
    "validate_sop_handoff_runner_payload",
]