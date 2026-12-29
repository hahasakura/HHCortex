"""WebSocket upgrade tests for the runner control socket (GET /runners/connect)."""

from __future__ import annotations

import hashlib
import time
from typing import Any

import pytest
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient, WebSocketDenialResponse

from hhcortex.domain import constants, models
from hhcortex.httpapi import create_app, new_server, runner_ws, runners

GOOD_TOKEN = "afr_control_socket_test"
GOOD_TOKEN_HASH = hashlib.sha256(GOOD_TOKEN.encode("utf-8")).hexdigest()


class _FakeRunnersRepo:
    def __init__(self) -> None:
        self.tasks: dict[str, models.RunnerTask] = {}

    async def runner_session_by_hash(self, session_hash: str) -> models.Runner | None:
        if session_hash == GOOD_TOKEN_HASH:
            return models.Runner(
                id="runner-1",
                owner_user_id=7,
                session_token_hash=session_hash,
            )
        return None

    async def runner_task(self, task_id: str) -> models.RunnerTask | None:
        return self.tasks.get(task_id)


class _FakeStore:
    def __init__(self) -> None:
        self.runners = _FakeRunnersRepo()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENTFLOW_AUTH_REQUIRED",
        "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN",
        "AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT",
        "AGENTFLOW_RUNNER_DB_POLL_INTERVAL",
        "AGENTFLOW_PREVIEW_LOCAL_LOGIN",
    ):
        monkeypatch.delenv(name, raising=False)


def _build_app() -> tuple[Any, _FakeRunnersRepo, Any]:
    store = _FakeStore()
    server = new_server(store=store, docker_ready=False)
    runners.register_routes(server)
    return server, store.runners, create_app(server)


def _wait_for_conn(
    client: TestClient,
    hub: runner_ws.RunnerControlHub,
    runner_id: str = "runner-1",
    timeout: float = 2.0,
) -> runner_ws.RunnerControlConn:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        conn = client.portal.call(lambda: hub.conns.get(runner_id))
        if conn is not None:
            return conn
        time.sleep(0.01)
    pytest.fail("runner control socket was not registered")


def _wait_unregistered(
    client: TestClient,
    hub: runner_ws.RunnerControlHub,
    runner_id: str = "runner-1",
    timeout: float = 2.0,
) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.portal.call(lambda: runner_id not in hub.conns):
            return True
        time.sleep(0.01)
    return False


def test_runner_control_connect_routes_and_http_fallback() -> None:
    server, _repo, app = _build_app()
    templates = {route.template for route in server._routes}
    assert "/runners/connect" in templates
    assert "/runners/ws" not in templates
    ws_routes = [route for route in app.router.routes if isinstance(route, WebSocketRoute)]
    assert [route.path for route in ws_routes] == ["/runners/connect"]

    with TestClient(app) as client:
        denied = client.get("/runners/connect")
        assert denied.status_code == 401
        assert denied.json()["error"] == "invalid runner session"

        upgrade_required = client.get(
            "/runners/connect",
            headers={"Authorization": f"Bearer {GOOD_TOKEN}"},
        )
        assert upgrade_required.status_code == 400
        assert "websocket upgrade is not supported" in upgrade_required.text


def test_runner_control_websocket_auth_subprotocol_and_feature_headers() -> None:
    server, _repo, app = _build_app()
    hub = server.runners.runner_controls

    with TestClient(app) as client:
        for headers in ({}, {"Authorization": "Bearer afr_wrong"}):
            with (
                pytest.raises(WebSocketDenialResponse) as exc_info,
                client.websocket_connect("/runners/connect", headers=headers),
            ):
                pass
            assert exc_info.value.status_code == 401
            assert "invalid runner session" in exc_info.value.content.decode("utf-8")
        assert client.portal.call(lambda: list(hub.conns)) == []

        headers = {
            "Authorization": f"Bearer {GOOD_TOKEN}",
            runner_ws.RUNNER_SSH_HOST_KEY_PROBE_HEADER: "1",
            runner_ws.RUNNER_DOCKER_SANDBOX_LIMITS_HEADER: "1",
            runner_ws.RUNNER_PRIVILEGED_SANDBOX_HEADER: "1",
            runner_ws.RUNNER_TUNNEL_CONNECTION_HEADER: "preview-connection-1",
        }
        with client.websocket_connect(
            "/runners/connect",
            headers=headers,
            subprotocols=[runner_ws.RUNNER_TUNNEL_PROTOCOL],
        ) as ws:
            assert ws.accepted_subprotocol == runner_ws.RUNNER_TUNNEL_PROTOCOL
            conn = _wait_for_conn(client, hub)
            assert conn.owner_user_id == 7
            assert conn.supports_ssh_host_key_probe is True
            assert conn.supports_docker_sandbox_limits is True
            assert conn.supports_privileged_sandbox is True
            assert conn.preview_connection == "preview-connection-1"
            assert conn.subprotocol == runner_ws.RUNNER_TUNNEL_PROTOCOL
        assert _wait_unregistered(client, hub)

        with client.websocket_connect(
            "/runners/connect",
            headers={"Authorization": f"Bearer {GOOD_TOKEN}"},
        ) as ws:
            assert ws.accepted_subprotocol is None
            conn = _wait_for_conn(client, hub)
            assert conn.supports_ssh_host_key_probe is False
            assert conn.supports_docker_sandbox_limits is False
            assert conn.supports_privileged_sandbox is False
            assert conn.preview_connection == ""
            assert conn.subprotocol == ""
        assert _wait_unregistered(client, hub)


def test_runner_control_websocket_workspace_rpc_and_hello_reconciliation() -> None:
    server, repo, app = _build_app()
    hub = server.runners.runner_controls
    repo.tasks = {
        "task-cancel": models.RunnerTask(
            id="task-cancel",
            runner_id="runner-1",
            lease_owner="runner-1",
            desired_state=constants.RunnerTaskDesiredCancel,
        ),
        "task-other": models.RunnerTask(
            id="task-other",
            runner_id="runner-1",
            lease_owner="runner-2",
            desired_state=constants.RunnerTaskDesiredCancel,
        ),
        "task-idle": models.RunnerTask(
            id="task-idle",
            runner_id="runner-1",
            lease_owner="runner-1",
            desired_state="",
        ),
    }

    with TestClient(app) as client:
        with client.websocket_connect(
            "/runners/connect",
            headers={"Authorization": f"Bearer {GOOD_TOKEN}"},
        ) as ws:
            conn = _wait_for_conn(client, hub)
            assert conn.supports_docker_sandbox_limits is False

            limited = client.portal.call(
                hub.request_workspace,
                "runner-1",
                models.RunnerWorkspaceRequest(
                    run_id="ws-run",
                    operation="prepare",
                    sandbox=models.RunnerSandboxSpec(
                        profile=models.SandboxProfile(driver="docker", memory_mib=128)
                    ),
                ),
            )
            assert limited.status == 409
            assert limited.code == constants.WorkspaceErrorConversationSetup
            assert limited.error == constants.RunnerDockerSandboxLimitsUpgradeMessage

            privileged = client.portal.call(
                hub.request_workspace,
                "runner-1",
                models.RunnerWorkspaceRequest(
                    run_id="ws-run",
                    operation="prepare",
                    sandbox=models.RunnerSandboxSpec(
                        profile=models.SandboxProfile(driver="docker", privileged=True)
                    ),
                ),
            )
            assert privileged.status == 409
            assert privileged.code == constants.WorkspaceErrorConversationSetup
            assert privileged.error == constants.RunnerPrivilegedSandboxUpgradeMessage

            progress: list[Any] = []
            future = client.portal.start_task_soon(
                hub.request_workspace,
                {"docker_build_progress": progress.append},
                "runner-1",
                models.RunnerWorkspaceRequest(run_id="ws-run", operation="tree"),
            )
            request = ws.receive_json()
            assert request["type"] == "workspace.request"
            request_id = request["requestId"]
            assert request_id
            assert request["observeImageBuild"] is True

            ws.send_json(
                {
                    "type": "workspace.image_progress",
                    "requestId": request_id,
                    "imageBuildProgress": {"id": "build-1", "step": "step 1/2"},
                }
            )
            deadline = time.monotonic() + 2.0
            while not progress and time.monotonic() < deadline:
                time.sleep(0.01)
            assert len(progress) == 1
            assert progress[0].id == "build-1"
            assert progress[0].step == "step 1/2"

            ws.send_json(
                {
                    "type": "workspace.response",
                    "requestId": request_id,
                    "workspaceResponse": {"status": 200, "payload": {"ok": True}},
                }
            )
            response = future.result(timeout=5)
            assert response["status"] == 200
            assert response["payload"] == {"ok": True}

            # Unknown responses and unrelated messages are ignored; hello
            # reconciles only tasks owned by this runner with a desired cancel.
            ws.send_json(
                {
                    "type": "workspace.response",
                    "requestId": "missing",
                    "workspaceResponse": {"status": 404},
                }
            )
            ws.send_json({"type": "ignored"})
            ws.send_json(
                {
                    "type": "hello",
                    "activeTaskIds": ["missing", "task-other", "task-idle", "task-cancel"],
                }
            )
            control = ws.receive_json()
            assert control == {
                "type": "task.control",
                "taskId": "task-cancel",
                "desiredState": constants.RunnerTaskDesiredCancel,
            }
        assert _wait_unregistered(client, hub)


def test_runner_control_websocket_agent_tool_invalid_session() -> None:
    server, _repo, app = _build_app()
    hub = server.runners.runner_controls

    with TestClient(app) as client:
        with client.websocket_connect(
            "/runners/connect",
            headers={"Authorization": f"Bearer {GOOD_TOKEN}"},
        ) as ws:
            _wait_for_conn(client, hub)
            ws.send_json(
                {
                    "type": "agent_tool.request",
                    "requestId": "tool-1",
                    "toolRequest": {
                        "token": "missing-gateway-token",
                        "body": {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                    },
                }
            )
            response = ws.receive_json()
            assert response == {
                "type": "agent_tool.response",
                "requestId": "tool-1",
                "toolResponse": {"error": "invalid conversation gateway"},
            }
        assert _wait_unregistered(client, hub)


def test_runner_control_websocket_read_timeout_drops_silent_keeps_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_ws, "runnerWSReadTimeout", 0.5)
    server, _repo, app = _build_app()
    hub = server.runners.runner_controls

    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/runners/connect",
            headers={"Authorization": f"Bearer {GOOD_TOKEN}"},
        ) as ws,
    ):
        conn = _wait_for_conn(client, hub)
        for _ in range(4):
            ws.send_json({"type": "ignored"})
            time.sleep(0.15)
            assert client.portal.call(lambda: hub.conns.get("runner-1") is conn)
        # Once the runner goes silent the socket is dropped after the read timeout.
        assert _wait_unregistered(client, hub, timeout=2.0)
