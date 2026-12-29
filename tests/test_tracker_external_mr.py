"""Tracker external merge request and GitHub HTTP tests."""

from __future__ import annotations

import httpx

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.tracker import Service


async def test_sync_refreshes_external_deliveries_with_registering_user_credential():
    store = await repo.open_test()
    try:
        await store.users.put_user(models.User(login_name="alice"))
        user = await store.users.user_by_login_name("alice")
        assert user is not None
        for host, platform, token in (
            ("ghe.example.com", constants.GitPlatformGitHub, "ghe-token"),
            ("gitlab.example.org", constants.GitPlatformGitLab, "gl-token"),
        ):
            await store.users.save_git_http_credential(
                user.id,
                "",
                models.GitHTTPCredentialSecret(
                    name=host, platform=platform, host=host, token=token
                ),
            )
        rows = [
            (
                "ghe:ghe.example.com/team/svc",
                "https://ghe.example.com/team/svc/pull/4",
                4,
                user.id,
            ),
            (
                "gitlab:gitlab.example.org/group/sub/app",
                "https://gitlab.example.org/group/sub/app/-/merge_requests/3",
                3,
                user.id,
            ),
            (
                "gitlab:gitlab.example.org/group/other",
                "https://gitlab.example.org/group/other/-/merge_requests/1",
                1,
                0,
            ),
        ]
        for project, url, iid, by in rows:
            await store.delivery.ensure_mr_delivery_state(
                project, iid, url, "ISSUE-1"
            )
            await store.delivery.set_mr_delivery_registered_by(project, iid, by)

        def handler(request: httpx.Request) -> httpx.Response:
            raw_path = request.url.raw_path.decode("ascii")
            path = raw_path.split("?", 1)[0]
            if (
                request.headers.get("Authorization") == "Bearer ghe-token"
                and path == "/repos/team/svc/pulls/4"
            ):
                return httpx.Response(
                    200,
                    json={
                        "number": 4,
                        "state": "closed",
                        "merged": True,
                        "merged_at": "2026-11-01T10:00:00Z",
                        "base": {"ref": "main"},
                    },
                )
            if (
                request.headers.get("PRIVATE-TOKEN") == "gl-token"
                and path == "/projects/group%2Fsub%2Fapp/merge_requests/3"
            ):
                return httpx.Response(
                    200,
                    json={
                        "iid": 3,
                        "state": "opened",
                        "target_branch": "develop",
                    },
                )
            return httpx.Response(404)

        svc = Service()
        await svc.configure_with_store(models.SyncConfig(), store)
        svc.git_host_api_base = "https://git.example.test"
        svc.git_host_http_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        await svc.sync_mr_delivery_states_once(store)

        states = await store.delivery.mr_delivery_states_map(
            [
                models.MRDeliveryKey(project=rows[0][0], iid=4),
                models.MRDeliveryKey(project=rows[1][0], iid=3),
                models.MRDeliveryKey(project=rows[2][0], iid=1),
            ]
        )
        ghe = states[(rows[0][0], 4)]
        assert ghe.state == "merged"
        assert ghe.target_branch == "main"
        assert ghe.merged_at is not None
        gl = states[(rows[1][0], 3)]
        assert gl.state == "opened"
        assert gl.target_branch == "develop"
        assert gl.checked_at is not None
        orphan = states[(rows[2][0], 1)]
        assert orphan.checked_at is None
    finally:
        await store.close()


async def test_github_tracker_uses_registering_users_host_credential():
    store = await repo.open_test()
    try:
        await store.users.put_user(models.User(login_name="github-speaker"))
        user = await store.users.user_by_login_name("github-speaker")
        assert user is not None
        await store.users.save_git_http_credential(
            user.id,
            "",
            models.GitHTTPCredentialSecret(
                name="GitHub",
                platform=constants.GitPlatformGitHub,
                host="github.com",
                token="fake-github-http-credential",
            ),
        )
        project = "github:example/private-test"
        await store.delivery.ensure_mr_delivery_state(
            project, 5, "https://github.com/example/private-test/pull/5", ""
        )
        await store.delivery.set_mr_delivery_registered_by(project, 5, user.id)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("Authorization") != (
                "Bearer fake-github-http-credential"
            ):
                return httpx.Response(403)
            return httpx.Response(
                200,
                json={"number": 5, "state": "open", "base": {"ref": "main"}},
            )

        svc = Service()
        await svc.configure_with_store(models.SyncConfig(), store)
        svc.github_api_base = "https://github.example.test"
        svc.github_http_factory = lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        await svc.sync_mr_delivery_states_once(store)
        state = (
            await store.delivery.mr_delivery_states_map(
                [models.MRDeliveryKey(project=project, iid=5)]
            )
        )[(project, 5)]
        assert state.state == "opened", (
            f"new per-host credential was ignored: state={state.state}, "
            f"registered_by={state.registered_by}"
        )
    finally:
        await store.close()