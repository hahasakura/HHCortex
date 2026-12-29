"""Tracker merge and branch merge request tests."""

from __future__ import annotations

import httpx
import pytest

from hhcortex.domain import models
from hhcortex.tracker import (
    ERR_NO_OPEN_MR,
    GitHubPull,
    Service,
    TrackerError,
    github_pulls_into,
    gongfeng_mrs_into,
    parse_gongfeng_mr_open_id,
    parse_gongfeng_mr_records,
    parse_gongfeng_open_mr,
)
from tests.test_tracker_helpers import MCPGateway, ProjectAuthFixture


def test_parse_gongfeng_mr_open_id():
    cases = [
        (
            "wrapped data array with opened MR",
            '{"data":[{"id":26947209,"iid":59,"state":"opened"},{"id":1,"iid":2,"state":"merged"}]}',
            26947209,
            59,
            True,
        ),
        ("top level array", '[{"id":10,"iid":3,"state":"opened"}]', 10, 3, True),
        ("single object", '{"id":7,"iid":1,"state":"opened"}', 7, 1, True),
        (
            "skips merged takes opened",
            '{"data":[{"id":1,"iid":1,"state":"merged"},{"id":2,"iid":2,"state":"opened"}]}',
            2,
            2,
            True,
        ),
        ("all merged means no open MR", '{"data":[{"id":1,"iid":1,"state":"merged"}]}', 0, 0, False),
        ("empty list", '{"data":[]}', 0, 0, False),
        ("garbage payload", "<html>gateway error</html>", 0, 0, False),
    ]
    for name, raw, want_id, want_iid, want_ok in cases:
        got_id, got_iid, got_ok = parse_gongfeng_mr_open_id(raw)
        assert got_ok is want_ok, name
        if got_ok:
            assert (got_id, got_iid) == (want_id, want_iid), name


async def test_merge_source_branch_mr_requires_client():
    s = Service()
    with pytest.raises(TrackerError) as exc_info:
        await s.merge_source_branch_mr("proj", "feature/x")
    assert str(exc_info.value) != ERR_NO_OPEN_MR


def test_parse_gongfeng_open_mr_skips_wrong_target():
    raw = (
        '{"data":[{"id":1,"iid":10,"state":"opened","target_branch":"master"},'
        '{"id":2,"iid":11,"state":"opened","target_branch":"agentflow/integration"}]}'
    )
    assert parse_gongfeng_open_mr(raw, "agentflow/integration") == (2, 11, True)
    assert parse_gongfeng_open_mr(raw, "") == (1, 10, True)


async def test_ensure_and_merge_branch_mr_validates_promotion():
    s = Service()
    assert (
        await s.ensure_and_merge_branch_mr("proj", "main", "main", "", "") == ""
    )
    with pytest.raises(TrackerError) as exc_info:
        await s.ensure_and_merge_branch_mr(
            "proj", "agentflow/integration", "main", "", ""
        )
    assert str(exc_info.value) != ERR_NO_OPEN_MR
    with pytest.raises(TrackerError):
        await s.ensure_and_merge_branch_mr("", "agentflow/integration", "main", "", "")


async def test_ensure_and_merge_branch_mr_creates_then_merges():
    state = {"searches": 0, "created_title": "", "created_target": "", "merge_type": "", "merge_msg": ""}

    def respond(name: str, args: dict) -> str:
        if name == "search_merge_request":
            state["searches"] += 1
            if state["searches"] == 1:
                return '{"data":[]}'
            return (
                '{"data":[{"id":99,"iid":7,"state":"opened",'
                '"target_branch":"agentflow/integration"}]}'
            )
        if name == "create_merge_request":
            state["created_title"] = args.get("title", "")
            state["created_target"] = args.get("target_branch", "")
            return '{"id":99,"iid":7,"state":"opened"}'
        if name == "merge_merge_request":
            state["merge_type"] = args.get("merge_type", "")
            state["merge_msg"] = args.get("merge_commit_message", "")
            return '{"state":"merged"}'
        pytest.fail(f"unexpected tool {name}")
        return "{}"

    gw = MCPGateway(respond)
    s = Service()
    s.gongfeng = gw.client()
    title = "AgentFlow: issue #30 → agentflow/integration"
    ref = await s.ensure_and_merge_branch_mr(
        "proj", "feature/fix-issue-30", "agentflow/integration", title, "body"
    )
    assert ref == "!7"
    assert state["created_title"] == title
    assert state["created_target"] == "agentflow/integration"
    assert state["merge_type"] == "merge"
    assert state["merge_msg"] == title
    names = [name for name, _ in gw.calls]
    assert names == [
        "search_merge_request",
        "create_merge_request",
        "search_merge_request",
        "merge_merge_request",
    ]


async def test_ensure_and_merge_branch_mr_reuses_open_target_mr():
    state = {"created": False}

    def respond(name: str, args: dict) -> str:
        if name == "search_merge_request":
            return (
                '{"data":[{"id":88,"iid":4,"state":"opened",'
                '"target_branch":"agentflow/integration"}]}'
            )
        if name == "create_merge_request":
            state["created"] = True
            return '{"ok":true}'
        if name == "merge_merge_request":
            return '{"state":"merged"}'
        pytest.fail(f"unexpected tool {name}")
        return "{}"

    gw = MCPGateway(respond)
    s = Service()
    s.gongfeng = gw.client()
    ref = await s.ensure_and_merge_branch_mr(
        "proj", "feature/x", "agentflow/integration", "title", "body"
    )
    assert ref == "!4"
    assert not state["created"]


async def test_ensure_and_merge_branch_mr_creates_reuses_and_merges():
    state = {"searches": 0}

    def respond(name: str, args: dict) -> str:
        if name == "search_merge_request":
            state["searches"] += 1
            if state["searches"] == 1:
                return "[]"
            return '[{"id":27000042,"iid":42,"state":"opened"}]'
        return '{"ok":true}'

    gw = MCPGateway(respond)
    s = Service()
    s.gongfeng = gw.client()
    ref = await s.ensure_and_merge_branch_mr(
        "team/service", "agentflow/integration", "release/2026", "", ""
    )
    assert ref == "!42"
    names = [name for name, _ in gw.calls]
    assert names == [
        "search_merge_request",
        "create_merge_request",
        "search_merge_request",
        "merge_merge_request",
    ]
    first_args = gw.calls[0][1]
    assert first_args["source_branch"] == "agentflow/integration"
    assert first_args["target_branch"] == "release/2026"


def test_branch_mrs_into_keep_only_target_and_carry_heads():
    raw = (
        '{"data":['
        '{"id":101,"iid":7,"state":"merged","source_branch":"feature/x",'
        '"target_branch":"master","sha":"old","web_url":"https://git.example.com/g/r/merge_requests/7"},'
        '{"id":102,"iid":9,"state":"opened","source_branch":"feature/x",'
        '"target_branch":"release","sha":"new"},'
        '{"id":103,"iid":11,"state":"opened","source_branch":"feature/other",'
        '"target_branch":"master"},'
        '{"id":104,"iid":12,"state":"opened","target_branch":"master","sha":"tip"}'
        "]}"
    )
    got = gongfeng_mrs_into(parse_gongfeng_mr_records(raw), "g/r", "feature/x", "master")
    assert len(got) == 2
    assert got[0].iid == 7 and got[0].head_sha == "old" and got[0].gongfeng_state == "merged"
    assert got[1].iid == 12 and got[1].head_sha == "tip"
    assert gongfeng_mrs_into(parse_gongfeng_mr_records(raw), "g/r", "feature/x", "main") == []

    pulls = []
    for index, (head, sha, base, state) in enumerate(
        [
            ("feat", "old", "main", "closed"),
            ("feat", "new", "release", "open"),
            ("other", "x", "main", "open"),
            ("feat", "tip", "main", "open"),
        ]
    ):
        pulls.append(
            GitHubPull(
                number=index + 1,
                state=state,
                head_ref=head,
                head_sha=sha,
                base_ref=base,
            )
        )
    prs = github_pulls_into(pulls, "github:o/r", "feat", "main")
    assert len(prs) == 2
    assert prs[0].state == "closed" and prs[0].head_sha == "old"
    assert prs[1].state == "opened" and prs[1].head_sha == "tip"
    assert prs[1].target_branch == "main"


async def test_find_branch_mrs_into_reads_with_run_credentials():
    auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_header = request.headers.get("Authorization", "")
        auth.append(auth_header)
        if auth_header == "Bearer revoked":
            return httpx.Response(401)
        if (
            request.url.path != "/repos/o/r/pulls"
            or request.url.params.get("base") != "main"
            or request.url.params.get("head") != "o:feat"
        ):
            pytest.fail(f"unexpected request {request.url}")
        return httpx.Response(
            200,
            json=[
                {
                    "number": 4,
                    "state": "open",
                    "head": {"ref": "feat", "sha": "tip"},
                    "base": {"ref": "main"},
                },
                {
                    "number": 3,
                    "state": "closed",
                    "merged_at": "2026-11-01T00:00:00Z",
                    "head": {"ref": "feat", "sha": "old"},
                    "base": {"ref": "main"},
                },
            ],
        )

    s = Service()
    s.github_api_base = "https://github.test"
    s.github_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    s.project_auth = ProjectAuthFixture(
        credentials={
            1: {"github.com": models.GitHTTPCredentialSecret(token="first-owner")},
            2: {"github.com": models.GitHTTPCredentialSecret(token="run-owner")},
        },
        projects={
            "first": models.Project(id="first", owner_id=1),
            "run": models.Project(id="run", owner_id=2),
        },
        users={
            1: models.User(id=1, git_token="first-owner"),
            2: models.User(id=2, git_token="run-owner"),
        },
        repos=[
            models.Repository(
                id="a",
                project_id="first",
                provider="github",
                gongfeng_project_id="github:o/r",
            ),
            models.Repository(
                id="b",
                project_id="run",
                provider="github",
                gongfeng_project_id="github:o/r",
            ),
        ],
    )
    try:
        q = models.BranchMRQuery(
            project_id="run",
            remote_project="github:o/r",
            source_branch="feat",
            target_branch="main",
            git_token="pushed-with",
        )
        mrs = await s.find_branch_mrs_into(q)
        assert len(mrs) == 2
        assert mrs[0].state == "opened" and mrs[0].head_sha == "tip"
        assert mrs[1].state == "merged" and mrs[1].head_sha == "old"

        q.git_token = ""
        await s.find_branch_mrs_into(q)
        assert auth == ["Bearer pushed-with", "Bearer run-owner"]

        q.git_token = "revoked"
        with pytest.raises(TrackerError) as exc_info:
            await s.find_branch_mrs_into(q)
        assert "本轮责任人的 Git Token" in str(exc_info.value)

        gf = models.BranchMRQuery(
            project_id="run",
            remote_project="group/r",
            source_branch="feat",
            target_branch="main",
            responsible_user_id=9,
        )
        with pytest.raises(TrackerError) as exc_info:
            await s.find_branch_mrs_into(gf)
        assert "本轮责任人 9" in str(exc_info.value)
    finally:
        await s.github_http.aclose()