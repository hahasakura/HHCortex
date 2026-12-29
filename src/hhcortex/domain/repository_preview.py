"""Repository-aware preview build planning helpers."""

from __future__ import annotations

import hashlib
import posixpath
import re

from .constants import PreviewBuildNodeID, RepositoryPreviewSitesDir
from .models import (
    ArtifactContract,
    PreviewRepository,
    RepositoryPreviewBuild,
    Run,
    RunPreview,
)
from .preview import (
    preview_contract_index,
    preview_contract_static,
)
from .run import run_repository_contexts

repository_preview_build_dir = ".agentflow/previews"
_GO_INT_RE = re.compile(r"[+-]?[0-9]+")


def repository_preview_prefix(run_id: str) -> str:
    digest = hashlib.sha256(run_id.encode("utf-8")).digest()
    return digest[:8].hex() + "-"


def run_repository_preview_build(run: Run, attempt: int) -> RepositoryPreviewBuild | None:
    contract = run.workflow_snapshot.preview
    repos = run_repository_contexts(run)
    if not preview_contract_static(contract) or len(repos) < 2 or attempt <= 0:
        return None
    build = RepositoryPreviewBuild(
        source_path=posixpath.join(
            repository_preview_build_dir, repository_preview_prefix(run.id) + str(attempt)
        ),
        index_file=preview_contract_index(contract),
    )
    for repo in repos:
        name = (
            (repo.name or "").strip()
            or repo.workspace_dir
            or repo.repository_id
            or "工作区"
        )
        build.repositories.append(PreviewRepository(name=name, workspace_dir=repo.workspace_dir))
    return build


def repository_preview_site_dir(repository_index: int) -> str:
    return f"{RepositoryPreviewSitesDir}/{repository_index + 1}"


def repository_preview_build_artifact(build: RepositoryPreviewBuild) -> ArtifactContract:
    return ArtifactContract(
        name="frontend-preview",
        path=posixpath.join(build.source_path, build.index_file),
        required=True,
    )


def run_built_preview_source(run: Run) -> str:
    node = run.nodes.get(PreviewBuildNodeID)
    if node is not None:
        build = run_repository_preview_build(run, node.attempt)
        if build is not None:
            artifact = repository_preview_build_artifact(build)
            for result in run.artifacts:
                if (
                    result.node_id == PreviewBuildNodeID
                    and result.attempt == node.attempt
                    and result.name == artifact.name
                    and result.path == artifact.path
                ):
                    return build.source_path
    contract = run.workflow_snapshot.preview
    if contract is not None:
        return contract.source_path
    return ""


def run_preview_has_repository_sites(preview: RunPreview) -> bool:
    source = preview.source_path or ""
    directory, base = posixpath.split(source)
    # POSIX dirname cleans "." for empty or relative names without a slash.
    if source == "":
        directory = "."
        base = ""
    if directory != repository_preview_build_dir:
        return False
    prefix = repository_preview_prefix(preview.run_id)
    if not base.startswith(prefix):
        return False
    attempt = base[len(prefix) :]
    if not _GO_INT_RE.fullmatch(attempt):
        return False
    return int(attempt) > 0


__all__ = [
    "repository_preview_build_artifact",
    "repository_preview_build_dir",
    "repository_preview_prefix",
    "repository_preview_site_dir",
    "run_built_preview_source",
    "run_preview_has_repository_sites",
    "run_repository_preview_build",
]