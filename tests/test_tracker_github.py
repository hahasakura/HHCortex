"""Tracker GitHub integration tests."""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.tracker import GitHubPull, Service, TrackerError


async def _seed_github_owner(store, login: str, token: str) -> int:
    await store.users.put_user(
        models.User(login_name=login, git_token=token)
    )
    user = await store.users.user_by_login_name(login)
    assert user is not None
    if token != "":
        await store.users.save_git_http_credential(
            user.id,
            "",
            models.GitHTTPCredentialSecret(
                name="GitHub",
                host="github.com",
                platform=constants.GitPlatformGitHub,
                token=token,
            ),
        )
    return user.id


async def test_github_import_preserves_local_work_and_merge_checks_confirmation():
    store = await repo.open_test()
    try:
        owner_id = await _seed_github_owner(
            store, "github-owner", "project-owner-token"
        )
        await store.projects.put_project(
            models.Project(id="public", name="Public", owner_id=owner_id)
        )
        repository = models.Repository(
            id="github-repo",
            project_id="public",
            provider="github",
            name="repo",
            gongfeng_project_id="github:example/repo",
            default_branch="main",
            web_url="https://github.com/example/repo",
        )
        await store.catalog.put_repository(repository)
        merge_allowed = [False]
        wrong_credentials: list[str] = []
        unexpected: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("Authorization") != "Bearer project-owner-token":
                wrong_credentials.append(request.headers.get("Authorization", ""))
            if (
                request.method == "GET"
                and request.url.path == "/repos/example/repo/issues"
            ):
                return httpx.Response(
                    200,
                    content=(
                        '[{"id":10,"number":2,"title":"Remote issue",'
                        '"body":"Original brief","state":"open",'
                        '"html_url":"https://github.com/example/repo/issues/2"},'
                        '{"id":11,"number":3,"title":"PR","pull_request":{}}]'
                    ),
                )
            if (
                request.method == "GET"
                and request.url.path == "/repos/example/repo/pulls"
            ):
                return httpx.Response(
                    200,
                    content=(
                        '[{"number":7,"state":"open",'
                        '"head":{"ref":"feature/work","sha":"expected-head"},'
                        '"base":{"ref":"main"}}]'
                    ),
                )
            if (
                request.method == "PUT"
                and request.url.path == "/repos/example/repo/pulls/7/merge"
            ):
                body = json.loads(request.content.decode("utf-8"))
                assert body["sha"] == "expected-head"
                return httpx.Response(200, json={"merged": merge_allowed[0]})
            unexpected.append(f"{request.method} {request.url.path}")
            return httpx.Response(404)

        svc = Service()
        await svc.configure_with_store(models.SyncConfig(), store)
        svc.github_api_base = "https://github.example.test"
        svc.github_http_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        assert await svc.pull_github_issues(store, repository) == 1
        issue = await store.issues.issue("gh-github-repo-2")
        assert issue is not None and issue.source == "github"
        issue.description = "Locally clarified requirement"
        issue.status = "in_progress"
        await store.issues.put_issue(issue)
        await svc.pull_github_issues(store, repository)
        got = await store.issues.issue(issue.id)
        assert got is not None
        assert got.description == "Locally clarified requirement"
        assert got.status == "in_progress"
        with pytest.raises(TrackerError):
            await svc.ensure_and_merge_branch_mr(
                repository.gongfeng_project_id, "feature/work", "main", "Title", ""
            )
        merge_allowed[0] = True
        ref = await svc.ensure_and_merge_branch_mr(
            repository.gongfeng_project_id, "feature/work", "main", "Title", ""
        )
        assert ref == "#7"
        assert wrong_credentials == []
        assert unexpected == []
    finally:
        await store.close()


def test_github_pull_merged_ref_and_delivery_state():
    at = dt.datetime(2026, 11, 13, 4, 0, 0)
    cases = [
        (
            "merged flag",
            GitHubPull(number=7, merged=True, state="closed"),
            True,
            "merged",
        ),
        (
            "merged_at only",
            GitHubPull(number=7, merged_at=at, state="closed"),
            True,
            "merged",
        ),
        ("closed unmerged", GitHubPull(number=7, state="closed"), False, "closed"),
        ("open", GitHubPull(number=7, state="open"), False, "opened"),
    ]
    for name, pull, merged, state in cases:
        assert pull.merged_() is merged, name
        assert pull.delivery("github:example/repo").state == state, name
        assert pull.ref() == "#7", name


async def test_github_merge_branch_short_circuits_merged_pull_and_reopens_closed():
    store = await repo.open_test()
    try:
        owner_id = await _seed_github_owner(
            store, "github-owner", "project-owner-token"
        )
        await store.projects.put_project(
            models.Project(id="public", name="Public", owner_id=owner_id)
        )
        repository = models.Repository(
            id="github-repo",
            project_id="public",
            provider="github",
            name="repo",
            gongfeng_project_id="github:example/repo",
            default_branch="main",
            web_url="https://github.com/example/repo",
        )
        await store.catalog.put_repository(repository)
        pulls = {
            "merged-flag": (
                '[{"number":11,"state":"closed","merged":true,'
                '"head":{"ref":"merged-flag","sha":"a"},'
                '"base":{"ref":"main"}}]'
            ),
            "merged-at": (
                '[{"number":12,"state":"closed",'
                '"merged_at":"2026-11-13T04:00:00Z",'
                '"head":{"ref":"merged-at","sha":"b"},'
                '"base":{"ref":"main"}}]'
            ),
            "closed": (
                '[{"number":13,"state":"closed",'
                '"head":{"ref":"closed","sha":"c"},'
                '"base":{"ref":"main"}}]'
            ),
        }
        writes: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path == "/repos/example/repo/pulls":
                head = request.url.params.get("head", "")
                assert request.url.params.get("base") == "main"
                return httpx.Response(200, content=pulls[head[len("example:") :]])
            if request.method == "POST" and path == "/repos/example/repo/pulls":
                writes.append("POST")
                return httpx.Response(
                    200,
                    content=(
                        '{"number":21,"state":"open",'
                        '"head":{"ref":"closed","sha":"new-head"},'
                        '"base":{"ref":"main"}}'
                    ),
                )
            if (
                request.method == "PUT"
                and path == "/repos/example/repo/pulls/21/merge"
            ):
                writes.append("PUT 21")
                body = json.loads(request.content.decode("utf-8"))
                assert body["sha"] == "new-head"
                return httpx.Response(200, json={"merged": True})
            return httpx.Response(404)

        svc = Service()
        await svc.configure_with_store(models.SyncConfig(), store)
        svc.github_api_base = "https://github.example.test"
        svc.github_http_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        for branch, want in (("merged-flag", "#11"), ("merged-at", "#12")):
            ref = await svc.ensure_and_merge_branch_mr(
                repository.gongfeng_project_id, branch, "main", "Title", ""
            )
            assert ref == want
        assert writes == []
        ref = await svc.ensure_and_merge_branch_mr(
            repository.gongfeng_project_id, "closed", "main", "", ""
        )
        assert ref == "#21"
        assert writes == ["POST", "PUT 21"]
    finally:
        await store.close()


async def test_github_import_uses_the_importing_project_owners_token():
    store = await repo.open_test()
    try:
        projects = [
            ("a-no-token", "owner-no-token", ""),
            ("m-member", "owner-with-access", "access-token"),
            ("z-other", "owner-other", "other-token"),
        ]
        repos: dict[str, models.Repository] = {}
        for project_id, login, token in projects:
            owner_id = await _seed_github_owner(store, login, token)
            await store.projects.put_project(
                models.Project(id=project_id, name=project_id, owner_id=owner_id)
            )
            repository = models.Repository(
                id="repo-" + project_id,
                project_id=project_id,
                provider="github",
                name="private",
                gongfeng_project_id="github:example/private",
                default_branch="main",
                web_url="https://github.com/example/private",
            )
            await store.catalog.put_repository(repository)
            repos[project_id] = repository
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization", "")
            seen.append(auth)
            if auth not in ("Bearer access-token", "Bearer other-token"):
                return httpx.Response(404)
            return httpx.Response(
                200,
                content=(
                    '[{"id":10,"number":2,"title":"Private issue",'
                    '"body":"secret","state":"open"}]'
                ),
            )

        svc = Service()
        await svc.configure_with_store(models.SyncConfig(), store)
        svc.github_api_base = "https://github.example.test"
        svc.github_http_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        cases = [
            ("m-member", "Bearer access-token", True),
            ("z-other", "Bearer other-token", True),
            ("a-no-token", "", False),
        ]
        for project_id, want_auth, want_imported in cases:
            seen.clear()
            error: Exception | None = None
            count = 0
            try:
                count = await svc.pull_github_issues(store, repos[project_id])
            except Exception as exc:
                error = exc
            assert seen == [want_auth], project_id
            stored = await store.issues.issue("gh-repo-" + project_id + "-2")
            assert want_imported == (error is None and count == 1 and stored is not None)
    finally:
        await store.close()