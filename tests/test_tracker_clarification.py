"""Tracker clarification tests."""

from __future__ import annotations

from hhcortex.domain import models
from hhcortex.tracker import Service
from tests.test_tracker_helpers import MCPGateway, MemIssueStore, ProjectAuthFixture


async def test_write_back_clarification_to_gongfeng_issue():
    seen: list[tuple[str, dict]] = []

    def respond(name: str, args: dict) -> str:
        seen.append((name, args))
        return "{}"

    gw = MCPGateway(respond)
    svc = Service()
    svc.gongfeng = gw.client()
    st = MemIssueStore(
        repositories={
            "repo": models.Repository(
                id="repo", provider="gongfeng", gongfeng_project_id="org/repo"
            )
        }
    )
    issue = models.Issue(
        id="gf-repo-7",
        source="gongfeng",
        repository_id="repo",
        external_ref=models.ExternalRef(external_id="88", external_iid=7),
    )
    await svc.write_back_clarification(st, issue, "## AgentFlow 澄清结论\n\n结论")
    assert len(seen) == 1
    name, args = seen[0]
    assert name == "create_issue_note"
    assert args["project_id"] == "org/repo"
    assert args["issue_id"] == 88


async def test_write_back_clarification_to_tapd_story():
    seen: list[tuple[str, dict]] = []

    def respond(name: str, args: dict) -> str:
        seen.append((name, args))
        return "{}"

    gw = MCPGateway(respond)
    svc = Service()
    svc.tapd = gw.client()
    st = MemIssueStore(
        projects={
            "alpha": models.Project(id="alpha", tapd_workspace_id="101"),
        }
    )
    issue = models.Issue(
        id="tapd-202",
        project_id="alpha",
        source="tapd",
        external_ref=models.ExternalRef(external_id="202"),
    )
    await svc.write_back_clarification(st, issue, "## AgentFlow 澄清结论\n\n结论")
    assert len(seen) == 1
    name, args = seen[0]
    assert name == "proxy_execute_tool"
    assert args["tool_name"] == "comments_create"
    tool_args = args["tool_args"]
    assert tool_args["workspace_id"] == "101"
    assert tool_args["entry_type"] == "story"
    assert tool_args["entry_id"] == "202"


async def test_write_back_clarification_acts_as_assignee_not_owner():
    svc = Service()
    await svc.configure_with_store(
        models.SyncConfig(tapdmcpurl="https://mcpgw.example/tapd"),
        ProjectAuthFixture(
            projects={
                "alpha": models.Project(
                    id="alpha", owner_id=1, tapd_workspace_id="101"
                )
            },
            users={
                1: models.User(id=1, login_name="owner"),
                2: models.User(id=2, login_name="assignee"),
            },
            servers=[
                models.MCPServerDefinition(
                    id="mcp-70-project-alpha",
                    market_id="70",
                    project_id="alpha",
                    scope="project",
                    transport="http",
                    url="https://mcpgw.example/tapd",
                    headers={"Authorization": "Bearer tapd-token"},
                )
            ],
        ),
    )
    client, source = await svc.tracker_client_for_write_back(
        "tapd", "alpha", models.Issue(project_id="alpha", assignee_user_id=2)
    )
    assert client.header("Authorization") == "Bearer tapd-token"
    assert source == "project-user:assignee"


async def test_write_back_clarification_falls_back_to_owner_without_assignee():
    svc = Service()
    await svc.configure_with_store(
        models.SyncConfig(tapdmcpurl="https://mcpgw.example/tapd"),
        ProjectAuthFixture(
            projects={
                "alpha": models.Project(
                    id="alpha", owner_id=1, tapd_workspace_id="101"
                )
            },
            users={1: models.User(id=1, login_name="owner")},
            servers=[
                models.MCPServerDefinition(
                    id="mcp-70-project-alpha",
                    market_id="70",
                    project_id="alpha",
                    scope="project",
                    transport="http",
                    url="https://mcpgw.example/tapd",
                    headers={"Authorization": "Bearer tapd-token"},
                )
            ],
        ),
    )
    client, source = await svc.tracker_client_for_write_back(
        "tapd", "alpha", models.Issue(project_id="alpha")
    )
    assert client.header("Authorization") == "Bearer tapd-token"
    assert source == "project-owner:owner"