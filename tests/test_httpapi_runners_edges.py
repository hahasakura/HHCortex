"""Runner edge-case tests.

The main runner management, claim and preview flows are already covered by
``tests/test_httpapi_runs_lane.py``; this file fills the remaining gaps:
bootstrap token failures, observation idempotency, cancel lease propagation,
cross-process long-poll discovery, machine-plane isolation, admin/ownership
redaction, legacy sandbox rejection and run-limit defaults/renewal.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from hhcortex.auth.types import AuthUser
from hhcortex.domain import constants, models
from hhcortex.httpapi import (
    auth_context,
    create_app,
    gate_mcp_binary,
    new_server,
    runner_binary,
    runners,
)
from hhcortex.repo import open_test


class FakeAuthClient:
    def __init__(self, users: dict[str, AuthUser] | None = None) -> None:
        self.users = dict(users or {})
        self._config: dict[str, Any] = {
            "session_secret": "test-secret",
            "app_domain": "",
            "auth_host": "",
            "app_token": "",
            "login_url": "",
        }

    def parse_signed_user(self, token: str) -> AuthUser:
        user = self.users.get(token)
        if user is None:
            raise ValueError("invalid token")
        return user

    def config(self) -> dict[str, Any]:
        return dict(self._config)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENTFLOW_AUTH_REQUIRED",
        "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN",
        "AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT",
        "AGENTFLOW_RUNNER_DB_POLL_INTERVAL",
        "AGENTFLOW_RUNNER_BINARY",
        "AGENTFLOW_GATE_MCP_BINARY",
        "AGENTFLOW_PREVIEW_LOCAL_LOGIN",
    ):
        monkeypatch.delenv(name, raising=False)


async def _seed_users(store: Any) -> FakeAuthClient:
    await store.users.put_user(
        models.User(id=101, login_name="owner", chinese_name="Owner")
    )
    await store.users.put_user(
        models.User(id=102, login_name="member", chinese_name="Member")
    )
    await store.users.put_user(
        models.User(id=103, login_name="admin", chinese_name="Admin")
    )
    await store.users.grant_platform_admin("admin")
    return FakeAuthClient(
        {
            "owner-token": AuthUser(id=101, login_name="owner", chinese_name="Owner"),
            "member-token": AuthUser(id=102, login_name="member", chinese_name="Member"),
            "admin-token": AuthUser(id=103, login_name="admin", chinese_name="Admin"),
        }
    )


def _headers(token: str) -> dict[str, str]:
    return {"Cookie": "agentflow_user=" + token, "Origin": "http://testserver"}


@asynccontextmanager
async def _env(
    *,
    store_path: Path | None = None,
    auth_client: Any = None,
    basic_user: str = "",
    basic_pass: str = "",
    register_binaries: bool = False,
    bind_script_path: Path | str | None = None,
) -> AsyncIterator[tuple[Any, Any, httpx.AsyncClient]]:
    store = await open_test(store_path) if store_path is not None else await open_test()
    try:
        server = new_server(
            store=store,
            auth_client=auth_client,
            basic_user=basic_user,
            basic_pass=basic_pass,
            bind_script_path=bind_script_path,
            docker_ready=False,
        )
        runners.register_routes(server)
        if register_binaries:
            runner_binary.register_routes(server)
            gate_mcp_binary.register_routes(server)
        app = create_app(server)
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers={"Accept-Encoding": "identity", "Accept-Language": "zh-CN"},
        ) as client:
            yield store, server, client
    finally:
        await store.close()


async def _bind_runner(
    client: httpx.AsyncClient, owner_token: str, **body: Any
) -> dict[str, Any]:
    issued = await client.post(
        "/api/runners/bind-codes", headers=_headers(owner_token)
    )
    assert issued.status_code == 200, issued.text
    payload: dict[str, Any] = {
        "name": "box",
        "os": "linux",
        "arch": "amd64",
        "version": "0.13.2",
        "maxConcurrency": 4,
    }
    payload.update(body)
    registered = await client.post(
        "/runners/register",
        headers={"X-Bootstrap-Token": issued.json()["code"]},
        json=payload,
    )
    assert registered.status_code == 200, registered.text
    data = registered.json()
    data["token"] = data["sessionToken"]
    data["auth"] = {"Authorization": "Bearer " + data["sessionToken"]}
    return data


async def _register_bootstrap(
    client: httpx.AsyncClient, token: str = "boot-secret", **body: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "platform-box",
        "os": "linux",
        "arch": "amd64",
        "version": "0.13.2",
        "maxConcurrency": 2,
    }
    payload.update(body)
    registered = await client.post(
        "/runners/register",
        headers={"X-Bootstrap-Token": token},
        json=payload,
    )
    assert registered.status_code == 200, registered.text
    data = registered.json()
    data["token"] = data["sessionToken"]
    data["auth"] = {"Authorization": "Bearer " + data["sessionToken"]}
    return data


async def test_runner_register_rejects_bad_bootstrap_token_and_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for configured, headers, status in (
        ("boot-secret", {}, 401),
        ("boot-secret", {"X-Bootstrap-Token": "wrong"}, 401),
        ("", {}, 503),
        ("", {"X-Bootstrap-Token": "anything"}, 401),
    ):
        monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", configured)
        async with _env() as (_store, _server, client):
            response = await client.post(
                "/api/runners/register", headers=headers, json={"name": "x"}
            )
            assert response.status_code == status, (configured, headers)
            if status == 401:
                assert response.json() == {"error": "invalid bind token"}


async def test_runner_task_cancel_propagates_through_lease_and_cancels_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    async with _env() as (_store, _server, client):
        runner = await _register_bootstrap(
            client, runtimes=[{"provider": "mock", "status": "online"}]
        )
        auth = runner["auth"]
        created = await client.post(
            "/api/runners/tasks", json={"provider": "mock", "prompt": "work"}
        )
        assert created.status_code == 201, created.text
        task_id = created.json()["id"]
        claimed = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["mock"], "capacity": 1},
        )
        assert claimed.status_code == 200, claimed.text
        started = await client.post(
            f"/runners/tasks/{task_id}/start", headers=auth, json={}
        )
        assert started.status_code == 200, started.text
        canceled = await client.post(
            f"/api/runners/tasks/{task_id}/cancel", json={}
        )
        assert canceled.status_code == 200, canceled.text
        renewed = await client.post(
            f"/runners/tasks/{task_id}/lease/renew", headers=auth, json={}
        )
        assert renewed.status_code == 200, renewed.text
        assert renewed.json()["desiredState"] == constants.RunnerTaskDesiredCancel

        queued = await client.post(
            "/api/runners/tasks", json={"provider": "mock", "prompt": "never runs"}
        )
        assert queued.status_code == 201, queued.text
        queued_id = queued.json()["id"]
        canceled_queued = await client.post(
            f"/api/runners/tasks/{queued_id}/cancel", json={}
        )
        assert canceled_queued.status_code == 200, canceled_queued.text
        final = await client.get(f"/api/runners/tasks/{queued_id}", headers=auth)
        assert final.status_code == 200, final.text
        assert final.json()["status"] == constants.RunnerTaskCanceled


async def test_runner_observation_upload_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    async with _env() as (store, _server, client):
        runner = await _register_bootstrap(
            client, runtimes=[{"provider": "codex", "status": "online"}]
        )
        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-observation",
                runner_id=runner["runnerId"],
                provider="codex",
                status=constants.RunnerTaskRunning,
                lease_owner=runner["runnerId"],
                run_id="run-observable",
                node_id="work",
                max_attempts=1,
            )
        )
        observation = {
            "category": "usage",
            "name": "usage.final",
            "phase": "finish",
            "message": "final model usage",
            "provider": "codex",
            "model": "gpt-test",
            "usage": {"inputTokens": 12, "outputTokens": 5, "totalTokens": 17},
            "source": {
                "layer": "executor",
                "adapter": "codex-jsonl-v1",
                "provider": "codex",
                "protocol": "jsonl",
            },
        }
        body = {
            "events": [
                {
                    "seq": 1,
                    "type": "observation",
                    "data": json.dumps(observation, separators=(",", ":")),
                }
            ]
        }
        for attempt in range(2):
            response = await client.post(
                "/runners/tasks/rt-observation/events",
                headers=runner["auth"],
                json=body,
            )
            assert response.status_code == 200, (attempt, response.text)
        stored = await store.runners.runner_task_events("rt-observation")
        assert [(event.seq, event.type) for event in stored] == [
            (1, "observation")
        ]


async def test_runner_task_claim_finds_task_inserted_by_another_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "2s")
    monkeypatch.setenv("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "25ms")
    async with _env(store_path=tmp_path / "hhcortex.db") as (store, _server, client):
        runner = await _register_bootstrap(
            client, runtimes=[{"provider": "mock", "status": "online"}]
        )
        pending = asyncio.create_task(
            client.post(
                "/runners/tasks/claim",
                headers=runner["auth"],
                json={"availableRuntimes": ["mock"], "capacity": 1},
            )
        )
        await asyncio.sleep(0.075)
        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-other-process",
                provider="mock",
                status=constants.RunnerTaskQueued,
                max_attempts=1,
            )
        )
        response = await asyncio.wait_for(pending, timeout=1.0)
        assert response.status_code == 200, response.text
        assert response.json()["task"]["id"] == "rt-other-process"


def test_is_runner_agent_path_matrix() -> None:
    agent_paths = [
        "/runners/install.sh",
        "/runners/agentflow-runner",
        "/runners/agentflow-gate-mcp",
        "/runners/health",
        "/runners/register",
        "/runners/heartbeat",
        "/runners/tasks/claim",
        "/runners/tasks/rt-1/events",
        "/api/runners/register",
        "/api/runners/disconnect",
        "/api/runners/heartbeat",
        "/api/runners/tasks/claim",
        "/api/runners/tasks/rt-1",
        "/api/runners/tasks/rt-1/start",
        "/api/runners/tasks/rt-1/lease/renew",
        "/api/runners/tasks/rt-1/events",
        "/api/runners/tasks/rt-1/complete",
        "/api/runners/tasks/rt-1/control",
    ]
    for path in agent_paths:
        assert auth_context.is_runner_agent_path(path) is True, path
    management_paths = [
        "/api/runners",
        "/api/runners/tasks",
        "/api/runners/tasks/rt-1/cancel",
        "/api/runs",
        "/api/runnersX",
    ]
    for path in management_paths:
        assert auth_context.is_runner_agent_path(path) is False, path


async def test_runner_claim_rejects_legacy_and_privileged_sandboxes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    async with _env() as (store, _server, client):
        runner = await _register_bootstrap(
            client, runtimes=[{"provider": "mock", "status": "online"}]
        )
        heartbeat = await client.post(
            "/runners/heartbeat",
            headers=runner["auth"],
            json={"version": constants.RunnerVersionEvolutionReplay},
        )
        assert heartbeat.status_code == 200, heartbeat.text
        now = dt.datetime.now(dt.UTC)
        profiles = [
            (
                "old-local",
                models.SandboxProfile(
                    id="old-local", driver=constants.SandboxDriverLocal
                ),
                "",
            ),
            (
                "privileged",
                models.SandboxProfile(
                    id="privileged",
                    driver=constants.SandboxDriverDocker,
                    privileged=True,
                ),
                "",
            ),
            (
                "privileged-action",
                models.SandboxProfile(
                    id="privileged-action",
                    driver=constants.SandboxDriverDocker,
                    privileged=True,
                ),
                constants.RunnerTaskActionIntegrate,
            ),
            (
                "native",
                models.SandboxProfile(
                    id="native", driver=constants.SandboxDriverNative
                ),
                "",
            ),
        ]
        for index, (task_id, profile, action) in enumerate(profiles):
            created = now + dt.timedelta(seconds=index)
            await store.runners.put_runner_task(
                models.RunnerTask(
                    id=task_id,
                    run_id="run-" + task_id,
                    runner_id=runner["runnerId"],
                    provider="mock",
                    command="true",
                    status=constants.RunnerTaskQueued,
                    max_attempts=1,
                    created_at=created,
                    updated_at=created,
                    sandbox=models.RunnerSandboxSpec(profile=profile),
                    action=action,
                )
            )
        claimed = await client.post(
            "/runners/tasks/claim",
            headers=runner["auth"],
            json={"availableRuntimes": ["mock"], "capacity": 1, "noWait": True},
        )
        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["task"]["id"] == "native"
        old = await store.runners.runner_task("old-local")
        assert old is not None and old.status == constants.RunnerTaskFailed
        assert "已移除的 local" in old.error
        for task_id in ("privileged", "privileged-action"):
            failed = await store.runners.runner_task(task_id)
            assert failed is not None and failed.status == constants.RunnerTaskFailed
            assert failed.error == constants.RunnerPrivilegedSandboxUpgradeMessage


async def test_runner_machine_plane_needs_no_user_identity_but_keeps_runner_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    monkeypatch.setenv("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "10ms")
    runner_bin = tmp_path / "agentflow-runner-linux-amd64"
    runner_bin.write_bytes(b"runner-binary")
    gate_bin = tmp_path / "agentflow-gate-mcp-linux-amd64"
    gate_bin.write_bytes(b"gate-binary")
    monkeypatch.setenv(
        "AGENTFLOW_RUNNER_BINARY",
        str(tmp_path / "agentflow-runner-{os}-{arch}"),
    )
    monkeypatch.setenv(
        "AGENTFLOW_GATE_MCP_BINARY",
        str(tmp_path / "agentflow-gate-mcp-{os}-{arch}"),
    )
    bind_script = Path("deploy/bind-cli.sh").resolve()
    async with _env(
        basic_user="preview",
        basic_pass="secret",
        register_binaries=True,
        bind_script_path=bind_script,
    ) as (_store, _server, client):
        for path in (
            "/runners/install.sh",
            "/runners/health",
            "/runners/agentflow-runner?os=linux&arch=amd64",
            "/runners/agentflow-gate-mcp?os=linux&arch=amd64",
        ):
            response = await client.get(path)
            assert response.status_code == 200, (path, response.text)

        registered = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": "boot-secret"},
            json={
                "name": "isolated-linux",
                "os": "linux",
                "arch": "amd64",
                "maxConcurrency": 1,
                "runtimes": [{"provider": "terminal", "status": "online"}],
            },
        )
        assert registered.status_code == 200, registered.text
        token = registered.json()["sessionToken"]
        assert token

        unauthorized = await client.post("/runners/heartbeat", json={})
        assert unauthorized.status_code == 401
        auth = {"Authorization": "Bearer " + token}
        heartbeat = await client.post(
            "/runners/heartbeat",
            headers=auth,
            json={"runtimes": [{"provider": "terminal", "status": "online"}]},
        )
        assert heartbeat.status_code == 200, heartbeat.text
        claim = await client.post(
            "/runners/tasks/claim",
            headers=auth,
            json={"availableRuntimes": ["terminal"], "capacity": 1},
        )
        assert claim.status_code == 204, claim.text

        management = await client.get("/api/runners")
        assert management.status_code == 401
        for path in (
            "/runners/bind-codes",
            "/runners/default",
            "/runners/runtimes",
            "/runners/tasks",
            "/runners/tasks/task-1/cancel",
        ):
            done = await client.post(path, json={})
            assert done.status_code == 404, (path, done.text)


async def test_runner_task_management_requires_admin_and_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    monkeypatch.setenv("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "boot-secret")
    async with _env() as (store, _server, client):
        await store.users.put_user(models.User(id=42, login_name="alice"))
        raw = "af_test_alice_token"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        await store.tokens.put_api_token(
            models.APIToken(
                id="tok-alice",
                user_id=42,
                name="t",
                prefix="af_test",
                token_hash=digest,
            )
        )
        alice = {"Authorization": "Bearer " + raw}
        for method, path in (
            ("GET", "/api/runners/tasks"),
            ("POST", "/api/runners/tasks"),
            ("POST", "/api/runners/tasks/rt-x/cancel"),
        ):
            denied = await client.request(
                method,
                path,
                headers=alice,
                json={"provider": "mock", "prompt": "rm -rf ~"},
            )
            assert denied.status_code == 403, (method, path, denied.text)

        owner = await _register_bootstrap(client, name="owner-box")
        other = await _register_bootstrap(client, name="other-box")
        await store.runners.put_runner_task(
            models.RunnerTask(
                id="rt-owned",
                runner_id=owner["runnerId"],
                provider="mock",
                status=constants.RunnerTaskQueued,
                max_attempts=1,
                invocation=models.RunnerInvocation(
                    repositories=[
                        models.RunnerRepository(
                            clone_url="https://git.example.com/a/b.git",
                            git_token="git-secret",
                        )
                    ]
                ),
            )
        )
        for path in ("/api/runners/tasks/rt-owned", "/api/runners/tasks/rt-owned/events"):
            hidden = await client.get(path, headers=other["auth"])
            assert hidden.status_code == 404, (path, hidden.text)
        visible = await client.get("/api/runners/tasks/rt-owned", headers=owner["auth"])
        assert visible.status_code == 200, visible.text
        assert "git-secret" not in visible.text


async def test_runner_run_limit_default_ownership_and_renewal() -> None:
    async with _env() as (store, _server, client):
        auth_client = await _seed_users(store)
        _server.auth_client = auth_client
        _server.schedule = None
        bound = await _bind_runner(client, "owner-token", maxConcurrency=1)
        runner_id = bound["runnerId"]
        path = f"/api/runners/{runner_id}/run-limit"

        mine = await client.get("/api/runners?mine=1", headers=_headers("owner-token"))
        assert mine.status_code == 200, mine.text
        assert len(mine.json()) == 1
        assert mine.json()[0]["runLimit"] == constants.DefaultRunnerRunLimit

        anonymous = await client.put(path, json={"runLimit": 3})
        assert anonymous.status_code == 401
        foreign = await client.put(
            path, headers=_headers("member-token"), json={"runLimit": 3}
        )
        assert foreign.status_code == 403
        for invalid in ({}, {"runLimit": -1}, {"runLimit": 1.5}):
            bad = await client.put(path, headers=_headers("owner-token"), json=invalid)
            assert bad.status_code == 400, invalid

        updated = await client.put(
            path, headers=_headers("owner-token"), json={"runLimit": 250}
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["runLimit"] == 250
        assert "sessionTokenHash" not in body

        heartbeat = await client.post(
            "/runners/heartbeat", headers=bound["auth"], json={}
        )
        assert heartbeat.status_code == 200, heartbeat.text
        assert heartbeat.json()["runLimit"] == 250
        mine = await client.get("/api/runners?mine=1", headers=_headers("owner-token"))
        assert mine.status_code == 200, mine.text
        assert mine.json()[0]["runLimit"] == 250
        assert mine.json()[0]["maxConcurrency"] == 1

        cleared = await client.put(
            path, headers=_headers("owner-token"), json={"runLimit": 0}
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["runLimit"] == 0

        issued = await client.post(
            "/api/runners/bind-codes", headers=_headers("owner-token")
        )
        assert issued.status_code == 200, issued.text
        renewed = await client.post(
            "/runners/register",
            headers={"X-Bootstrap-Token": issued.json()["code"]},
            json={"runnerId": runner_id, "maxConcurrency": 1},
        )
        assert renewed.status_code == 200, renewed.text
        assert renewed.json().get("runLimit") == 0
