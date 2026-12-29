"""Project, clone URL, public repository and approver tests."""

from __future__ import annotations

import pytest

from hhcortex.domain import clone_url, mr, project
from hhcortex.domain.models import (
    NodeApprovers,
    NodeRun,
    Project,
    ProjectMember,
    Repository,
    RepositoryContext,
    Run,
    TelemetryContext,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.user import DomainError


def test_strip_url_credentials():
    cases = {
        "https://user:s3cret-token@github.com/acme/app.git": "https://github.com/acme/app.git",
        "https://ghp_tokenAsUser@github.com/acme/app.git": "https://github.com/acme/app.git",
        "http://oauth2:abc@git.example.com/g/r.git": "http://git.example.com/g/r.git",
        "git://u:p@git.example.com/r.git": "git://git.example.com/r.git",
        "ssh://git:pw@git.example.com/g/r.git": "ssh://git@git.example.com/g/r.git",
        "ssh://git@git.example.com:2222/g/r.git": "ssh://git@git.example.com:2222/g/r.git",
        "git@github.com:acme/app.git": "git@github.com:acme/app.git",
        "https://github.com/acme/app.git": "https://github.com/acme/app.git",
        " https://github.com/acme/a@b.git ": "https://github.com/acme/a@b.git",
        "/srv/repos/app": "/srv/repos/app",
        "": "",
    }
    for raw, want in cases.items():
        assert clone_url.strip_url_credentials(raw) == want
    assert clone_url.url_has_credentials("https://x:y@h/r.git")
    assert not clone_url.url_has_credentials("ssh://git@h/r.git")
    assert not clone_url.url_has_credentials("git@h:r.git")
    public = project.public_repository(
        Repository(clone_url="https://user:s3cret-token@github.com/acme/app.git", git_token="t")
    )
    assert public.clone_url == "https://github.com/acme/app.git"
    assert public.git_token == ""


def test_repository_url_requires_a_host_and_supports_managed_git(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.review.test:8443")
    assert not project.parse_repository_url("Tencent/HHCortex")[1]
    github, ok = project.parse_repository_url("github:Tencent/HHCortex")
    assert ok and github.web_url == "https://github.com/Tencent/HHCortex"
    managed, ok = project.parse_repository_url("https://git.review.test:8443/group/repo/-/tree/main")
    assert ok and managed.project == "group/repo"
    assert managed.clone_url == "https://git.review.test:8443/group/repo.git"
    refs = mr.parse_gongfeng_mrs(
        "https://git.review.test:8443/group/repo/-/merge_requests/7 https://github.com/Tencent/HHCortex/pull/8"
    )
    assert len(refs) == 2
    assert refs[0].url == "https://git.review.test:8443/group/repo/-/merge_requests/7"
    assert refs[1].project == "github:Tencent/HHCortex"


def test_is_safe_gongfeng_project_id():
    for value in ("12345", "gateway", "legacy-project_id", "repo.v2"):
        assert project.is_safe_gongfeng_project_id(value), value
    for value in ("", " ", ".", "..", "repo..bak", "infra/cache", "infra\\cache", "repo name", "repo?x"):
        assert not project.is_safe_gongfeng_project_id(value), value


def test_parse_gongfeng_repo_url(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.example.com")
    cases = [
        ("https://git.example.com/infra/gateway", "infra/gateway", "gateway", None, True),
        ("https://git.example.com/infra/gateway/", "infra/gateway", "gateway", None, True),
        ("https://git.example.com/infra/gateway.git", "infra/gateway", "gateway", None, True),
        ("https://git.example.com/infra/gateway/-/tree/master", "infra/gateway", "gateway", None, True),
        ("https://git.example.com/infra/gateway/merge_requests/12", "infra/gateway", "gateway", None, True),
        ("https://git.example.com/tencent/infra/gateway", "tencent/infra/gateway", "gateway", None, True),
        ("git@git.example.com:infra/gateway.git", "infra/gateway", "gateway", "git@git.example.com:infra/gateway.git", True),
        (
            "ssh://git@git.example.com:22/infra/gateway.git",
            "infra/gateway",
            "gateway",
            "git@git.example.com:infra/gateway.git",
            True,
        ),
        ("git clone https://git.example.com/infra/gateway.git", "infra/gateway", "gateway", None, True),
        (
            "git clone git@git.example.com:infra/gateway.git",
            "infra/gateway",
            "gateway",
            "git@git.example.com:infra/gateway.git",
            True,
        ),
        ("git.example.com/infra/gateway", "infra/gateway", "gateway", None, True),
        ("infra/gateway", "infra/gateway", "gateway", None, True),
        ("tencent/infra/gateway", "tencent/infra/gateway", "gateway", None, True),
        ("http://git.example.com/infra/gateway", "infra/gateway", "gateway", None, True),
        ("https://github.com/infra/gateway", "", "", "", False),
        ("/srv/project", "", "", "", False),
        ("gateway", "", "", "", False),
        ("infra/../etc", "", "", "", False),
        ("  ", "", "", "", False),
        ("https://git.example.com/infra/gateway foo", "", "", "", False),
    ]
    for raw, proj, name, clone, ok in cases:
        info, got_ok = project.parse_gongfeng_repo_url(raw)
        assert got_ok == ok, (raw, info)
        if not ok:
            continue
        assert info.project == proj, raw
        assert info.name == name, raw
        web = "https://git.example.com/" + proj
        assert info.web_url == web, raw
        assert info.clone_url == (clone or web + ".git"), raw


def test_public_repository_and_pull_request_identity(monkeypatch):
    monkeypatch.setenv("AGENTFLOW_GONGFENG_HOST", "git.example.com")
    for raw in (
        "https://github.com/Tencent/HHCortex",
        "git@github.com:Tencent/HHCortex.git",
        "github:Tencent/HHCortex",
        "https://github.com/Tencent/HHCortex/tree/main",
    ):
        got, ok = project.parse_repository_url(raw)
        assert ok, raw
        assert got.project == "github:Tencent/HHCortex", raw
        assert got.clone_url == "https://github.com/Tencent/HHCortex.git", raw
    for raw in (
        "https://github.com.attacker.invalid/owner/repo",
        "https://user:secret@github.com/owner/repo",
        "https://github.com/../repo",
        "https://github.com/owner",
    ):
        assert not project.parse_repository_url(raw)[1], raw
    p, n, u, ok = mr.parse_gongfeng_mr("Delivered https://github.com/Tencent/HHCortex/pull/123")
    assert ok and p == "github:Tencent/HHCortex" and n == 123
    assert u == "https://github.com/Tencent/HHCortex/pull/123"


def test_assign_repository_dirs_uses_first_level_subdirectory():
    single = [RepositoryContext(repository_id="id-1", name="gateway")]
    project.assign_repository_dirs(single)
    assert single[0].workspace_dir == "gateway"

    fallback = [RepositoryContext(repository_id="repo-id")]
    project.assign_repository_dirs(fallback)
    assert fallback[0].workspace_dir == "repo-id"

    multi = [
        RepositoryContext(repository_id="a", name="frontend"),
        RepositoryContext(repository_id="b", name="frontend"),
        RepositoryContext(repository_id="c", name="backend"),
    ]
    project.assign_repository_dirs(multi)
    assert [rc.workspace_dir for rc in multi] == ["frontend", "frontend-2", "backend"]


def test_catalog_visibility():
    assert project.catalog_owned("gslb", "gslb")
    assert not project.catalog_owned("", "gslb")
    assert project.catalog_shared_with("", False, "gslb")
    assert not project.catalog_shared_with("gslb", True, "gslb")
    assert project.catalog_shared_with("gslb", True, "igtm")
    assert not project.catalog_shared_with("gslb", False, "igtm")
    assert project.catalog_visible("gslb", False, "gslb")
    assert not project.catalog_visible("gslb", False, "igtm")
    assert project.asset_visible("", "gslb")
    assert project.asset_visible("gslb", "gslb")
    assert not project.asset_visible("igtm", "gslb")
    assert project.run_project_id(Run(execution_context=TelemetryContext(project_id="p")), "i") == "p"
    assert project.run_project_id(Run(), "i") == "i"


def test_project_members_none_default_helpers():
    empty = Project(owner_id=1)
    assert empty.members is None
    assert project.project_has_member(empty, 1)
    assert not project.project_has_member(empty, 2)
    assert project.project_has_writable_member(empty, 1)
    assert project.project_member_role(empty, 2) == ""
    proj = Project(
        id="p",
        owner_id=1,
        members=[
            ProjectMember(user_id=2, role="viewer"),
            ProjectMember(user_id=3, role="maintainer"),
            ProjectMember(user_id=4, role=" Member "),
        ],
    )
    assert project.project_has_member(proj, 2)
    assert not project.project_has_writable_member(proj, 2)
    assert project.project_has_writable_member(proj, 3)
    assert project.project_has_writable_member(proj, 4)
    assert project.project_member_role(proj, 3) == "maintainer"
    assert project.can_review_project_join(proj, 1)
    assert project.can_review_project_join(proj, 3)
    assert not project.can_review_project_join(proj, 4)
    assert project.project_credential_access(proj, 2, False) == (False, False)
    assert project.project_credential_access(proj, 3, False) == (True, True)
    assert project.project_credential_access(proj, 4, False) == (True, False)
    assert project.project_credential_access(proj, 99, True) == (True, True)


def test_node_approvers_normalize_and_allow():
    assert project.normalize_node_approvers(NodeApprovers()) is None
    assert project.normalize_node_approvers(None) is None
    got = project.normalize_node_approvers(NodeApprovers(user_ids=[7, 3, 7]))
    assert got is not None and got.user_ids == [7, 3]
    assert project.approvers_allow(got, 3, Project(), 0)
    assert not project.approvers_allow(got, 4, Project(), 0)
    assert not project.approvers_allow(got, 0, Project(), 0)
    assert project.approvers_empty(None)
    assert not project.approvers_allow(None, 3, Project(owner_id=3), 3)
    roles = project.normalize_node_approvers(NodeApprovers(roles=[" Owner", "owner", "responsible"]))
    assert roles is not None and roles.roles == ["owner", "responsible"] and roles.user_ids == []
    proj = Project(
        owner_id=1,
        members=[
            ProjectMember(user_id=2, role="maintainer"),
            ProjectMember(user_id=3, role="member"),
            ProjectMember(user_id=4, role="viewer"),
        ],
    )
    by_role = project.normalize_node_approvers(
        NodeApprovers(roles=["owner", "maintainer", "member", "responsible"])
    )
    assert project.approvers_allow(by_role, 1, proj, 0)
    assert project.approvers_allow(by_role, 2, proj, 0)
    assert project.approvers_allow(by_role, 3, proj, 0)
    assert not project.approvers_allow(by_role, 4, proj, 0)
    assert project.approvers_allow(by_role, 9, proj, 9)
    assert not project.approvers_allow(NodeApprovers(user_ids=[1]), 2, proj, 2)


def test_validate_workflow_approvers_and_attach():
    wf = WorkflowDefinition(
        nodes=[
            WorkflowNode(id="a", type="approval", approvers=NodeApprovers(user_ids=[1])),
            WorkflowNode(id="b", type="agent", approvers=NodeApprovers(user_ids=[1])),
        ]
    )
    with pytest.raises(DomainError, match="only approval nodes can designate approvers"):
        project.validate_workflow_approvers(wf)

    wf = WorkflowDefinition(nodes=[WorkflowNode(id="a", type="approval", approvers=NodeApprovers(user_ids=[0]))])
    with pytest.raises(DomainError, match="invalid approver user id 0"):
        project.validate_workflow_approvers(wf)

    wf = WorkflowDefinition(nodes=[WorkflowNode(id="a", type="approval", approvers=NodeApprovers(roles=["boss"]))])
    with pytest.raises(DomainError, match="unknown approver role"):
        project.validate_workflow_approvers(wf)

    good = WorkflowDefinition(
        nodes=[WorkflowNode(id="gate", type="approval", approvers=NodeApprovers(user_ids=[5]))]
    )
    nodes: dict[str, NodeRun | None] = {
        "gate": NodeRun(status="waiting_approval"),
        "other": NodeRun(status="waiting_approval"),
        "none": None,
    }
    project.attach_waiting_approvers({k: v for k, v in nodes.items() if v is not None}, good)
    assert nodes["gate"].approvers == NodeApprovers(user_ids=[5])
    assert nodes["other"].approvers is None