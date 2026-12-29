"""Preview build, detection, catalog and workspace preview tests."""

from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from hhcortex.domain import catalog, preview, preview_build, preview_detect, repository_preview
from hhcortex.domain.models import (
    NodeApprovers,
    PreviewContract,
    PreviewSession,
    Project,
    ProjectMember,
    RepositoryContext,
    Run,
    RunPreview,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
    WorkspacePreviewServiceRequest,
)
from hhcortex.domain.preview import InvalidPreviewBackendURLError
from hhcortex.domain.project import (
    approvers_allow,
    approvers_empty,
    normalize_node_approvers,
    parse_repository_url,
)
from hhcortex.domain.user import DomainError
from hhcortex.domain.workspace_preview_service import validate_workspace_preview_service_request

# --- Catalog helpers ---


def test_catalog_visibility():
    assert catalog.catalog_owned("gslb", "gslb")
    assert not catalog.catalog_owned("", "gslb")
    assert catalog.catalog_shared_with("", False, "gslb")
    assert not catalog.catalog_shared_with("gslb", True, "gslb")
    assert catalog.catalog_shared_with("gslb", True, "igtm")
    assert not catalog.catalog_shared_with("gslb", False, "igtm")
    assert catalog.catalog_visible("gslb", False, "gslb")
    assert not catalog.catalog_visible("gslb", False, "igtm")
    assert catalog.asset_visible("", "gslb")
    assert catalog.asset_visible("gslb", "gslb")
    assert not catalog.asset_visible("igtm", "gslb")
    run = Run()
    run.execution_context.project_id = "gslb"
    assert catalog.run_project_id(run, "igtm") == "gslb"
    assert catalog.run_project_id(Run(), "igtm") == "igtm"
    assert catalog.keep_catalog_project_id("  ", "old") == "old"
    assert catalog.keep_catalog_project_id(" new ", "old") == "new"


# --- Approver helpers ---


def test_node_approvers_normalize_and_allow():
    assert normalize_node_approvers(NodeApprovers()) is None
    assert normalize_node_approvers(None) is None
    got = normalize_node_approvers(NodeApprovers(user_ids=[7, 3, 7]))
    assert got.user_ids == [7, 3]
    assert approvers_allow(got, 3, Project(), 0)
    assert not approvers_allow(got, 4, Project(), 0)
    assert not approvers_allow(got, 0, Project(), 0)
    assert approvers_empty(None)
    assert not approvers_allow(None, 3, Project(owner_id=3), 3)
    roles = normalize_node_approvers(NodeApprovers(roles=[" Owner", "owner", "responsible"]))
    assert roles.roles == ["owner", "responsible"]
    assert roles.user_ids == []


def test_node_approvers_roles():
    project = Project(
        owner_id=1,
        members=[
            ProjectMember(user_id=2, role="maintainer"),
            ProjectMember(user_id=3, role="member"),
        ],
    )
    assert approvers_allow(NodeApprovers(roles=["owner"]), 1, project, 9)
    assert not approvers_allow(NodeApprovers(roles=["owner"]), 2, project, 9)
    assert approvers_allow(NodeApprovers(roles=["maintainer"]), 2, project, 9)
    assert not approvers_allow(NodeApprovers(roles=["maintainer"]), 3, project, 9)
    assert approvers_allow(NodeApprovers(roles=["member"]), 3, project, 9)
    assert not approvers_allow(NodeApprovers(roles=["member"]), 1, project, 9)
    assert approvers_allow(NodeApprovers(roles=["responsible"]), 9, project, 9)
    assert not approvers_allow(NodeApprovers(roles=["responsible"]), 1, project, 9)


# --- Preview build and detection ---


def test_attach_preview_build_uses_selected_executor():
    wf = WorkflowDefinition(
        id="front",
        preview=PreviewContract(enabled=True, executor_id="codex", model="test-model"),
        nodes=[
            WorkflowNode(id="impl", name="实现", type="script"),
            WorkflowNode(id="test", name="测试", type="script"),
        ],
        edges=[WorkflowEdge(id="e1", source="impl", target="test", when="success")],
    )
    got = preview_build.attach_preview_build(wf)
    assert len(got.nodes) == 3
    last = got.nodes[-1]
    assert last.id == "af-preview-build"
    assert last.agent_id == "af-preview-builder"
    assert last.executor_id == "codex"
    assert last.join_rule == "none_failed_min_one_success"
    prompt = preview_build.preview_build_prompt(got.preview)
    assert "base: './'" in prompt
    assert "./assets/" in prompt
    assert "拦截 fetch/XHR" in prompt
    assert "没有前端工程" in prompt
    assert "禁止在非前端仓库里编造静态站点" in prompt
    assert len(last.artifact_outputs) == 1
    assert last.artifact_outputs[0].path == "dist/index.html"
    assert any(e.source == "test" and e.target == "af-preview-build" for e in got.edges)
    agent = preview_build.preview_build_agent(got.preview)
    assert agent.model == "test-model"
    assert agent.executor_id == "codex"


def test_attach_preview_build_preserves_existing_node_and_defaults_join():
    for rule in ("", "all_success", "none_failed_min_one_success"):
        wf = WorkflowDefinition(
            preview=PreviewContract(enabled=True),
            nodes=[WorkflowNode(id="af-preview-build", join_rule=rule)],
        )
        got = preview_build.attach_preview_build(wf)
        want = rule or "none_failed_min_one_success"
        assert got.nodes[0].join_rule == want
        assert wf.nodes[0].join_rule == rule


def test_attach_preview_build_idempotent_and_stripped_from_catalog():
    wf = WorkflowDefinition(
        preview=PreviewContract(enabled=True),
        nodes=[WorkflowNode(id="impl", type="script")],
    )
    once = preview_build.attach_preview_build(wf)
    twice = preview_build.attach_preview_build(once)
    assert len(twice.nodes) == 2
    stripped = preview_build.strip_preview_build(twice)
    assert [n.id for n in stripped.nodes] == ["impl"]


def test_preview_contract_clamps_retention_to_30_days():
    from hhcortex.domain.constants import PreviewMaxRetentionSec

    contract = PreviewContract(enabled=True, retention_sec=90 * 24 * 3600)
    preview.preview_contract_normalize(contract)
    assert contract.retention_sec == PreviewMaxRetentionSec
    unset = PreviewContract(enabled=True)
    assert preview.preview_contract_retention(unset) == dt.timedelta(seconds=PreviewMaxRetentionSec)


def test_preview_contract_overrides_legacy_synthetic_executor():
    wf = WorkflowDefinition(
        preview=PreviewContract(enabled=True, executor_id="claude", model="custom"),
        nodes=[
            WorkflowNode(
                id="af-preview-build",
                agent_id="af-preview-builder",
                executor_id="codebuddy",
            )
        ],
    )
    got = preview_build.attach_preview_build(wf)
    assert got.nodes[0].executor_id == "claude"
    assert preview_build.preview_build_agent(got.preview).model == "custom"
    assert wf.nodes[0].executor_id == "codebuddy"


def test_normalize_preview_backend_url():
    assert preview.normalize_preview_backend_url(" https://api.example.com/v1 ") == "https://api.example.com/v1"
    with pytest.raises(InvalidPreviewBackendURLError):
        preview.normalize_preview_backend_url("javascript:alert(1)")
    with pytest.raises(InvalidPreviewBackendURLError):
        preview.normalize_preview_backend_url("https://user:pass@api.example.com")
    assert preview.normalize_preview_backend_url("  ") == ""


def test_preview_contract_and_session_branches():
    nil_contract = None
    assert not preview.preview_contract_static(nil_contract)
    assert preview.preview_contract_index(nil_contract) == "index.html"
    assert preview.preview_contract_source_or_dist(nil_contract) == "dist"
    assert preview.preview_contract_retention(nil_contract) != dt.timedelta(0)
    from hhcortex.domain.constants import PreviewMaxRetentionSec

    c = PreviewContract(enabled=True, source_path=" /dist\\site/ ", retention_sec=PreviewMaxRetentionSec + 1)
    preview.preview_contract_normalize(c)
    assert c.source_path == "dist/site"
    assert c.kind == "static"
    assert c.retention_sec == PreviewMaxRetentionSec
    for bad in (
        PreviewContract(enabled=True, kind="service"),
        PreviewContract(enabled=True, source_path="../x"),
    ):
        with pytest.raises(DomainError):
            preview.preview_contract_validate(bad)
    for raw in ("file:///x", "https://u:p@x", "https:///none"):
        with pytest.raises(InvalidPreviewBackendURLError):
            preview.normalize_preview_backend_url(raw)
    assert preview.normalize_preview_backend_url("https://x/path#frag") == "https://x/path"
    for status in ("pending", "archiving"):
        assert preview.run_preview_active_hold(RunPreview(status=status))
    now = dt.datetime.now(dt.UTC)
    assert not preview.preview_session_live(PreviewSession(revoked_at=now), now)
    assert not preview.preview_session_live(PreviewSession(expires_at=now - dt.timedelta(seconds=1)), now)
    assert preview.preview_session_live(PreviewSession(), now)


def test_detect_frontend_project(tmp_path: pathlib.Path):
    go_only = tmp_path / "go-only"
    go_only.mkdir()
    (go_only / "go.mod").write_text("module inventory-api\n", encoding="utf-8")
    (go_only / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    assert not preview_detect.detect_frontend_project(str(go_only))[0]

    api_only = tmp_path / "api-only"
    api_only.mkdir()
    (api_only / "package.json").write_text(
        '{"dependencies":{"express":"^4.19.0"},"scripts":{"start":"node server.js"}}', encoding="utf-8"
    )
    assert not preview_detect.detect_frontend_project(str(api_only))[0]

    nested = tmp_path / "nested"
    hidden = nested / "node_modules" / "some-pkg"
    hidden.mkdir(parents=True)
    (hidden / "index.html").write_text("<html></html>", encoding="utf-8")
    assert not preview_detect.detect_frontend_project(str(nested))[0]

    vite = tmp_path / "vite"
    vite.mkdir()
    (vite / "vite.config.ts").write_text("export default {}\n", encoding="utf-8")
    assert preview_detect.detect_frontend_project(str(vite)) == (True, "vite.config.ts")

    react = tmp_path / "react"
    react.mkdir()
    (react / "package.json").write_text(
        '{"dependencies":{"react":"18.3.1","react-dom":"18.3.1"}}', encoding="utf-8"
    )
    found, evidence = preview_detect.detect_frontend_project(str(react))
    assert found and evidence != ""

    static = tmp_path / "static"
    (static / "dist").mkdir(parents=True)
    (static / "dist" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    assert preview_detect.detect_frontend_project(str(static)) == (True, "dist/index.html")

    assert preview_detect.detect_frontend_project("  ") == (False, "工作区为空")
    assert preview_detect.detect_frontend_project(str(tmp_path / "missing")) == (False, "工作区不可读")


def test_preview_detect_skip_dir():
    deep = "d/" * preview_detect.max_preview_detect_depth + "leaf"
    shallow = "d/" * (preview_detect.max_preview_detect_depth - 1) + "leaf"
    cases = [
        ("node_modules", "node_modules", True),
        ("Node_Modules", "web/Node_Modules", True),
        (".git", ".git", True),
        ("src", "src", False),
        ("leaf", shallow, False),
        ("leaf", deep, True),
    ]
    for name, rel, want in cases:
        assert preview_detect.preview_detect_skip_dir(name, rel) is want, name


def test_frontend_file_evidence(tmp_path: pathlib.Path):
    def write(name: str, body: str) -> str:
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        return str(path)

    react_pkg = write("react.json", '{"dependencies":{"react":"18.3.1"}}')
    script_pkg = write("script.json", '{"scripts":{"dev":"VITE_X=1 vite --host"}}')
    api_pkg = write("api.json", '{"dependencies":{"express":"^4.19.0"}}')
    broken_pkg = write("broken.json", "{not json")
    cases = [
        ("", "dist/index.html", "index.html", True, "dist/index.html"),
        ("", "INDEX.HTM", "INDEX.HTM", True, "INDEX.HTM"),
        ("", "web/vite.config.ts", "vite.config.ts", True, "web/vite.config.ts"),
        (react_pkg, "app/package.json", "package.json", True, "app/package.json (react)"),
        (script_pkg, "package.json", "package.json", True, "package.json (scripts:vite)"),
        (api_pkg, "package.json", "package.json", False, ""),
        (broken_pkg, "package.json", "package.json", False, ""),
        ("", "main.go", "main.go", False, ""),
    ]
    for path, rel, name, want_hit, want_evidence in cases:
        got = preview_detect.frontend_file_evidence(path, rel, name)
        assert got == (want_hit, want_evidence), (rel, name)


# --- Repository preview and workspace preview service ---


def test_repository_preview_build_and_site_detection():
    run = Run(
        id="run-1",
        workflow_snapshot=WorkflowDefinition(preview=PreviewContract(enabled=True, index_file="main.html")),
        repositories=[
            RepositoryContext(repository_id="r1", name="", workspace_dir="web/a"),
            RepositoryContext(repository_id="r2", name="API", workspace_dir="web/b"),
        ],
    )
    assert repository_preview.repository_preview_site_dir(0) == "_hhcortex-sites/1"
    assert repository_preview.run_repository_preview_build(run, 0) is None
    single = Run(
        id="run-1",
        workflow_snapshot=WorkflowDefinition(preview=PreviewContract(enabled=True)),
        repository=RepositoryContext(repository_id="r1"),
    )
    assert repository_preview.run_repository_preview_build(single, 1) is None
    build = repository_preview.run_repository_preview_build(run, 2)
    assert build is not None
    prefix = repository_preview.repository_preview_prefix("run-1")
    assert build.source_path == f".agentflow/previews/{prefix}2"
    assert build.index_file == "main.html"
    assert [(r.name, r.workspace_dir) for r in build.repositories] == [
        ("web/a", "web/a"),
        ("API", "web/b"),
    ]
    artifact = repository_preview.repository_preview_build_artifact(build)
    assert artifact.path == f".agentflow/previews/{prefix}2/main.html"
    assert repository_preview.run_built_preview_source(run) == ""
    run.nodes["af-preview-build"] = type("N", (), {"attempt": 2})()
    run.artifacts.append(
        type(
            "A",
            (),
            {"node_id": "af-preview-build", "attempt": 2, "name": artifact.name, "path": artifact.path},
        )()
    )
    assert repository_preview.run_built_preview_source(run) == build.source_path
    assert repository_preview.run_preview_has_repository_sites(
        RunPreview(run_id="run-1", source_path=build.source_path)
    )
    assert not repository_preview.run_preview_has_repository_sites(
        RunPreview(run_id="run-1", source_path=f".agentflow/previews/{prefix}0")
    )
    assert not repository_preview.run_preview_has_repository_sites(
        RunPreview(run_id="run-1", source_path="other/x")
    )


def test_workspace_preview_service_request_validate():
    validate_workspace_preview_service_request(WorkspacePreviewServiceRequest(operation="start", name="web", command="npm run dev"))
    validate_workspace_preview_service_request(WorkspacePreviewServiceRequest(operation="status", name="web"))
    validate_workspace_preview_service_request(WorkspacePreviewServiceRequest(operation="stop", name="a-1"))
    bad = [
        WorkspacePreviewServiceRequest(operation="start", name="Web", command="npm run dev"),
        WorkspacePreviewServiceRequest(operation="start", name="-web", command="npm run dev"),
        WorkspacePreviewServiceRequest(operation="start", name="web", command=" "),
        WorkspacePreviewServiceRequest(operation="start", name="web", command="x" * (16 << 10) + "1"),
        WorkspacePreviewServiceRequest(operation="status", name="web", command="x"),
        WorkspacePreviewServiceRequest(operation="restart", name="web"),
    ]
    for request in bad:
        with pytest.raises(DomainError):
            validate_workspace_preview_service_request(request)


# --- Public repository, resource id and workspace preparation ---


def test_public_repository_and_pull_request_identity():
    for raw in (
        "https://github.com/Tencent/HHCortex",
        "git@github.com:Tencent/HHCortex.git",
        "github:Tencent/HHCortex",
        "https://github.com/Tencent/HHCortex/tree/main",
    ):
        got, ok = parse_repository_url(raw)
        assert ok, raw
        assert got.project == "github:Tencent/HHCortex"
        assert got.clone_url == "https://github.com/Tencent/HHCortex.git"
    for raw in (
        "https://github.com.attacker.invalid/owner/repo",
        "https://user:secret@github.com/owner/repo",
        "https://github.com/../repo",
        "https://github.com/owner",
    ):
        _, ok = parse_repository_url(raw)
        assert not ok, raw


def test_validate_resource_id():
    from hhcortex.domain.ids import validate_resource_id
    from hhcortex.domain.user import DomainError

    for ident in ("wa", "proj-ab12", "E2E_auto.v2", "需求-评审", "a" * 64):
        validate_resource_id(ident)
    for ident in ("", "wa bad", "a/b", "a\\b", "a?b", "a#b", "a%2Fb", "tab\tid", "nl\nid", "a" * 65):
        with pytest.raises(DomainError):
            validate_resource_id(ident)


def test_validate_workflow_preparation():
    from hhcortex.domain.user import DomainError
    from hhcortex.domain.workflow import validate_workflow_preparation

    script = WorkflowNode(id="script", type="script", run_on_workspace_rebuild=True)
    ordinary = WorkflowNode(id="ordinary", type="agent")
    cases = [
        ("default off", [ordinary], [], False),
        (
            "ordinary dependencies kept",
            [script, ordinary],
            [WorkflowEdge(source="ordinary", target="script")],
            False,
        ),
        ("only scripts", [WorkflowNode(id="agent", type="agent", run_on_workspace_rebuild=True)], [], True),
        ("legacy command", [WorkflowNode(id="command", type="command", run_on_workspace_rebuild=True)], [], False),
    ]
    for name, nodes, edges, invalid in cases:
        wf = WorkflowDefinition(nodes=nodes, edges=edges)
        if invalid:
            with pytest.raises(DomainError):
                validate_workflow_preparation(wf)
        else:
            validate_workflow_preparation(wf)


def test_artifact_blob_and_space_validation_aliases():
    from hhcortex.domain import artifact_blob, space

    assert artifact_blob.MaxSOPArtifactBytes == 20 << 20
    assert artifact_blob.MaxInlineRunnerArtifactBytes == 1 << 20
    assert str(artifact_blob.ErrArtifactTooLarge) == "artifact exceeds the file size limit"
    assert artifact_blob.runner_output_blob_id("t", "p") == artifact_blob.runner_output_blob_id("t", "p")
    assert space.valid_space_artifact_kind("browser")
    assert space.SpaceArtifactBodyLimit == 1 << 20