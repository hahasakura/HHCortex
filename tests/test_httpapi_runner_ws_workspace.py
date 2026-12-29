"""Runner control workspace RPC and relay tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from starlette.applications import Starlette
from starlette.routing import Route
from test_sandbox_support import FakeSandboxManager

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.engine import Engine
from hhcortex.gitwork import ssh as gitssh
from hhcortex.httpapi import assistant_activity, assistant_workspace_build, runner_ws
from hhcortex.httpapi.runner_preview_queue import RunnerWorkspaceUnavailableError
from hhcortex.repo.git_credentials import PlatformGitSSHHost


@pytest.fixture(autouse=True)
def _clean_ssh_known_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(gitssh.SSH_KNOWN_HOSTS_ENV, raising=False)


def _quiet_hub() -> runner_ws.RunnerControlHub:
    hub = runner_ws.RunnerControlHub()
    hub.startup_grace = 0
    hub.reconnect_wait = 2.0
    hub.handover_drain = 1.0
    return hub


def _test_conn(runner_id: str, maxsize: int = 4) -> runner_ws.RunnerControlConn:
    conn = runner_ws.RunnerControlConn(runner_id)
    conn.send = asyncio.Queue(maxsize=maxsize)
    conn.done = asyncio.Event()
    return conn


def _register_conn(hub: runner_ws.RunnerControlHub, conn: runner_ws.RunnerControlConn) -> None:
    with hub.mu:
        old = hub.conns.get(conn.runner_id)
        hub.conns[conn.runner_id] = conn
        hub._signal_registered()
    if old is not None:
        old.close()


async def _answer_once(
    hub: runner_ws.RunnerControlHub,
    conn: runner_ws.RunnerControlConn,
    *,
    status: int = 200,
    payload: Any = None,
    error: str = "",
    code: str = "",
) -> models.RunnerWorkspaceRequest:
    message = await asyncio.wait_for(conn.send.get(), timeout=3.0)
    if isinstance(message, runner_ws.RunnerControlMessage):
        msg_type = message.type
        request_id = message.request_id
        workspace_request = message.workspace_request
    else:
        msg_type = message.get("type")
        request_id = message.get("requestId", "")
        workspace_request = message.get("workspaceRequest")
    assert msg_type == "workspace.request", f"unexpected message {message!r}"
    assert request_id and workspace_request is not None
    hub.resolve_workspace(
        conn,
        request_id,
        models.RunnerWorkspaceResponse(status=status, payload=payload, error=error, code=code),
    )
    return workspace_request


def _start_request(
    hub: runner_ws.RunnerControlHub,
    runner_id: str,
    request: models.RunnerWorkspaceRequest,
    *,
    ctx: Any = None,
    timeout: float = 5.0,
) -> asyncio.Task[Any]:
    async def run() -> Any:
        return await asyncio.wait_for(hub.request_workspace(ctx, runner_id, request), timeout=timeout)

    return asyncio.create_task(run())


async def _wait_closed(conn: runner_ws.RunnerControlConn, timeout: float = 3.0) -> None:
    await asyncio.wait_for(conn.done.wait(), timeout=timeout)


async def _relay_engine(tmp_path: Any, name: str = "workspaces") -> tuple[Engine, Any]:
    store = await repo.open_test()
    engine = Engine(store, FakeSandboxManager(str(tmp_path / name)))
    return engine, store


def _relay_app(engine: Engine, hub: runner_ws.RunnerControlHub) -> Starlette:
    handler = runner_ws.handle_runner_workspace_relay(engine, hub)
    return Starlette(
        routes=[Route(runner_ws.RUNNER_WORKSPACE_RELAY_PATH, endpoint=handler, methods=["POST"])]
    )


@contextlib.asynccontextmanager
async def _serve_app(app: Any):
    import uvicorn

    class _Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    server = _Server(config)
    task = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + 5.0
        while not server.started:
            if task.done():
                task.result()
            if time.monotonic() > deadline:
                raise AssertionError("uvicorn server did not start")
            await asyncio.sleep(0.005)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except Exception:
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task


def _ssh_public_key() -> str:
    private = ed25519.Ed25519PrivateKey.generate()
    return (
        private.public_key()
        .public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        .decode()
        .strip()
    )


class _DeadlineContext:
    def __init__(self, seconds: float) -> None:
        self._event = asyncio.Event()
        self.deadline_exceeded = True
        self._timer = asyncio.create_task(self._expire(seconds))

    async def _expire(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> None:
        await self._event.wait()

    def error(self) -> BaseException | None:
        if self._event.is_set():
            return runner_ws.RunnerWorkspaceDeadlineExceededError("context deadline exceeded")
        return None

    def cancel(self) -> None:
        if not self._timer.done():
            self._timer.cancel()


class _CaptureSession:
    def __init__(self, activity: assistant_activity.AssistantActivityLog) -> None:
        self.activity = activity

    def notify(self, kind: str, value: Any) -> None:
        if kind == "thought":
            self.activity.add(value)


async def test_legacy_runner_file_request_waits_for_capacity() -> None:
    hub = _quiet_hub()
    conn = _test_conn("older-runner")
    _register_conn(hub, conn)
    try:
        request = models.RunnerWorkspaceRequest(
            run_id="run-a",
            operation=constants.RunnerWorkspaceOperationWrite,
            path="note.txt",
            content="example contents",
            expected_sha256="missing",
        )
        task = _start_request(hub, conn.runner_id, request)
        await _answer_once(hub, conn, status=429, error="too many workspace requests")
        retry = await _answer_once(hub, conn, status=200, payload={"sha256": "saved"})
        assert retry.operation == request.operation
        assert retry.path == request.path
        assert retry.content == request.content
        assert retry.expected_sha256 == request.expected_sha256
        got = await task
        assert got.status == 200
    finally:
        conn.close()


async def test_runner_workspace_offline_runner_fails_fast() -> None:
    hub = _quiet_hub()
    started = time.monotonic()
    with pytest.raises(RunnerWorkspaceUnavailableError):
        await hub.request_workspace(
            None,
            "runner-a",
            models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationTree),
        )
    assert time.monotonic() - started <= 0.5


async def test_runner_workspace_deadline_while_waiting_for_connection_reports_unavailable() -> None:
    hub = runner_ws.RunnerControlHub()
    ctx = _DeadlineContext(0.02)
    try:
        with pytest.raises(RunnerWorkspaceUnavailableError) as exc_info:
            await hub.request_workspace(
                ctx,
                "runner-a",
                models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationInfo),
            )
        err = exc_info.value
        assert isinstance(err, RunnerWorkspaceUnavailableError)
        assert isinstance(err, runner_ws.RunnerWorkspaceUnavailableTimeoutError)
        assert isinstance(err, TimeoutError)
    finally:
        ctx.cancel()


async def test_runner_workspace_waits_for_reconnect() -> None:
    hub = _quiet_hub()
    first = _test_conn("runner-a")
    _register_conn(hub, first)
    hub.unregister(first)

    task = _start_request(
        hub,
        "runner-a",
        models.RunnerWorkspaceRequest(run_id="run-a", operation=constants.RunnerWorkspaceOperationTree),
    )
    await asyncio.sleep(0.1)
    second = _test_conn("runner-a")
    _register_conn(hub, second)
    try:
        await _answer_once(hub, second, status=200, payload={"ok": True})
        got = await task
        assert got.payload == {"ok": True}
    finally:
        second.close()


async def test_runner_workspace_never_replays_delivered_request() -> None:
    hub = _quiet_hub()
    first = _test_conn("runner-a")
    _register_conn(hub, first)
    task = _start_request(
        hub,
        "runner-a",
        models.RunnerWorkspaceRequest(run_id="run-a", operation=constants.RunnerWorkspaceOperationWrite),
    )
    try:
        await asyncio.wait_for(first.send.get(), timeout=3.0)
        second = _test_conn("runner-a")
        _register_conn(hub, second)
        try:
            with pytest.raises(RunnerWorkspaceUnavailableError):
                await task
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(second.send.get(), timeout=0.1)
        finally:
            second.close()
    finally:
        first.close()


async def test_runner_workspace_relays_through_successor_after_handover() -> None:
    predecessor, successor = _quiet_hub(), _quiet_hub()
    predecessor.successor = successor.request_relayed
    old = _test_conn("runner-a")
    _register_conn(predecessor, old)

    predecessor.hand_over()
    await _wait_closed(old)
    task = _start_request(
        predecessor,
        "runner-a",
        models.RunnerWorkspaceRequest(run_id="run-a", operation=constants.RunnerWorkspaceOperationTerminal),
    )
    await asyncio.sleep(0.1)
    moved = _test_conn("runner-a")
    _register_conn(successor, moved)
    try:
        request = await _answer_once(successor, moved, status=200, payload="done")
        assert request.run_id == "run-a"
        assert request.operation == constants.RunnerWorkspaceOperationTerminal
        got = await task
        assert got.payload == "done"
    finally:
        moved.close()


async def test_runner_workspace_relayed_request_is_not_relayed_again() -> None:
    hub = _quiet_hub()
    hub.reconnect_wait = 0.05
    called = False

    def successor(_ctx: Any, _runner_id: str, _request: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("relayed request was relayed again")

    hub.successor = successor
    hub.hand_over()
    with pytest.raises(RunnerWorkspaceUnavailableError):
        await hub.request_relayed(
            None,
            "runner-a",
            models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationTree),
        )
    assert called is False


async def test_runner_workspace_relay_endpoint_requires_service_token(tmp_path: Any) -> None:
    hub = _quiet_hub()
    engine, store = await _relay_engine(tmp_path)
    try:
        app = _relay_app(engine, hub)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:

            async def post(token: str) -> int:
                headers = {runner_ws.CONTROL_TOKEN_HEADER: token} if token else {}
                response = await client.post(
                    runner_ws.RUNNER_WORKSPACE_RELAY_PATH,
                    content='{"runnerId":"runner-a","request":{"operation":"tree"}}',
                    headers=headers,
                )
                return response.status_code

            assert await post("") == 401
            engine.configure_control({"token": "service-secret"})
            assert await post("wrong") == 401
            assert await post("") == 401
    finally:
        await store.close()


async def test_runner_workspace_relay_over_http(tmp_path: Any) -> None:
    successor = _quiet_hub()
    successor_engine, successor_store = await _relay_engine(tmp_path, "successor")
    predecessor_engine, predecessor_store = await _relay_engine(tmp_path, "predecessor")
    try:
        successor_engine.configure_control({"token": "service-secret"})
        app = _relay_app(successor_engine, successor)
        async with _serve_app(app) as base_url:
            predecessor_engine.configure_control({"token": "service-secret", "api_url": base_url})
            predecessor = _quiet_hub()
            predecessor.successor = runner_ws.relay_runner_workspace_to_successor(predecessor_engine)
            predecessor.hand_over()

            moved = _test_conn("runner-a")
            _register_conn(successor, moved)
            try:
                task = _start_request(
                    predecessor,
                    "runner-a",
                    models.RunnerWorkspaceRequest(
                        run_id="run-a",
                        operation=constants.RunnerWorkspaceOperationFile,
                        path="README.md",
                    ),
                )
                request = await _answer_once(successor, moved, status=200, payload={"content": "hi"})
                assert request.path == "README.md"
                got = await task
                assert got.status == 200
                assert got.payload == {"content": "hi"}

                predecessor_engine.configure_control({"token": "stale", "api_url": base_url})
                with pytest.raises(RunnerWorkspaceUnavailableError) as exc_info:
                    await predecessor.request_workspace(
                        None,
                        "runner-a",
                        models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationTree),
                    )
                assert "401" in str(exc_info.value)
            finally:
                moved.close()
    finally:
        await successor_store.close()
        await predecessor_store.close()


async def test_runner_workspace_rpc_is_transient() -> None:
    hub = runner_ws.RunnerControlHub()
    conn = _test_conn("runner-a", maxsize=1)
    hub.conns[conn.runner_id] = conn
    task = _start_request(
        hub,
        conn.runner_id,
        models.RunnerWorkspaceRequest(run_id="run-a", operation=constants.RunnerWorkspaceOperationTree),
        timeout=1.0,
    )
    message = await asyncio.wait_for(conn.send.get(), timeout=3.0)
    assert isinstance(message, runner_ws.RunnerControlMessage)
    assert message.type == "workspace.request"
    assert message.request_id
    assert message.workspace_request is not None
    payload = {"entries": [], "truncated": False}
    hub.resolve_workspace(
        conn,
        message.request_id,
        models.RunnerWorkspaceResponse(payload=payload, status=200),
    )
    got = await task
    assert got.payload == payload
    assert len(hub.pending) == 0


async def test_runner_workspace_image_build_updates_conversation_while_preparing() -> None:
    hub = _quiet_hub()
    conn = _test_conn("runner-a")
    _register_conn(hub, conn)
    activity = assistant_activity.AssistantActivityLog()
    session = _CaptureSession(activity)
    ctx = asyncio.Event()
    ctx = assistant_workspace_build.with_assistant_docker_build_progress(ctx, session)
    task = asyncio.create_task(
        hub.request_workspace(
            ctx,
            conn.runner_id,
            models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationPrepare),
        )
    )
    try:
        request = await asyncio.wait_for(conn.send.get(), timeout=3.0)
        assert request.type == "workspace.request"
        assert request.observe_image_build is True
        hub.report_image_build(
            _test_conn("runner-b"),
            request.request_id,
            models.WorkspaceImageBuildProgress(id="foreign", step="unrelated"),
        )
        hub.report_image_build(
            conn,
            request.request_id,
            models.WorkspaceImageBuildProgress(id="a", step="启动构建"),
        )
        hub.report_image_build(
            conn,
            request.request_id,
            models.WorkspaceImageBuildProgress(id="a", step="导出镜像"),
        )
        events = activity.snapshot()
        assert len(events) == 1
        assert events[0].tool == assistant_workspace_build.ASSISTANT_DOCKER_BUILD_TOOL
        assert events[0].detail == "导出镜像"
        hub.report_image_build(
            conn,
            request.request_id,
            models.WorkspaceImageBuildProgress(id="a", done=True),
        )
        hub.resolve_workspace(conn, request.request_id, models.RunnerWorkspaceResponse(status=200))
        response = await asyncio.wait_for(task, timeout=3.0)
        assert response.status == 200
        events = activity.snapshot()
        assert len(events) == 2
        assert events[1].id == events[0].id
        assert events[1].kind == "toolDone"
        assert events[1].failed is False
    finally:
        conn.close()


async def test_runner_workspace_relays_image_build_progress_before_returning(tmp_path: Any) -> None:
    hub = _quiet_hub()
    conn = _test_conn("runner-a")
    _register_conn(hub, conn)
    engine, store = await _relay_engine(tmp_path)
    try:
        engine.configure_control({"token": "service-secret"})
        app = _relay_app(engine, hub)
        async with _serve_app(app) as base_url:
            engine.configure_control({"token": "service-secret", "api_url": base_url})
            updates: asyncio.Queue[Any] = asyncio.Queue(maxsize=2)
            from hhcortex import runtime

            ctx = runtime.with_docker_build_progress(asyncio.Event(), updates.put_nowait)
            forward = runner_ws.relay_runner_workspace_to_successor(engine)
            task = asyncio.create_task(
                forward(
                    ctx,
                    conn.runner_id,
                    models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationPrepare),
                )
            )
            try:
                request = await asyncio.wait_for(conn.send.get(), timeout=3.0)
                assert request.type == "workspace.request"
                assert request.observe_image_build is True
                want = models.WorkspaceImageBuildProgress(id="relayed-build", step="读取 Dockerfile")
                hub.report_image_build(conn, request.request_id, want)
                got_progress = await asyncio.wait_for(updates.get(), timeout=3.0)
                assert got_progress == want
                hub.resolve_workspace(conn, request.request_id, models.RunnerWorkspaceResponse(status=200))
                got = await asyncio.wait_for(task, timeout=3.0)
                assert got.status == 200
            finally:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
    finally:
        conn.close()
        await store.close()


async def test_runner_workspace_sends_scoped_platform_ssh_known_hosts(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = await repo.open_test()
    try:
        hub = _quiet_hub()
        hub.ssh_host_lookup = store.ssh_hosts.platform_ssh_known_hosts
        conn = _test_conn("runner-a")
        _register_conn(hub, conn)
        public_key = _ssh_public_key()
        preparation_pin = f"[gitlab.example.org]:2222 {public_key}\n"
        terminal_pin = f"terminal.example.org {public_key}\n"
        other_pin = f"other.example.org {public_key}\n"
        path = tmp_path / "known_hosts"
        path.write_text(terminal_pin + other_pin, encoding="utf-8")
        await store.ssh_hosts.create_platform_git_ssh_host(
            PlatformGitSSHHost(host="gitlab.example.org:2222", public_keys=public_key)
        )
        monkeypatch.setenv(gitssh.SSH_KNOWN_HOSTS_ENV, str(path))
        task = _start_request(
            hub,
            conn.runner_id,
            models.RunnerWorkspaceRequest(
                run_id="run-a",
                operation=constants.RunnerWorkspaceOperationTerminal,
                terminal=models.WorkspaceTerminalRequest(operation="open"),
                preparation_invocation=models.RunnerInvocation(
                    git_ssh_keys={
                        "ssh://git@gitlab.example.org:2222/group/repo.git": "checkout-identity"
                    }
                ),
                terminal_git_ssh_keys={"git@terminal.example.org:group/repo.git": "terminal-identity"},
            ),
        )
        try:
            got_request = await _answer_once(hub, conn, status=200)
            pins = got_request.git_ssh_known_hosts
            assert pins is not None
            assert pins.entries == preparation_pin + terminal_pin
            assert pins.read_failed is False
            result = await task
            assert result.status == 200
        finally:
            conn.close()
    finally:
        await store.close()


async def test_runner_workspace_relay_hydrates_conversation_ssh_known_hosts(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    predecessor, successor = _quiet_hub(), _quiet_hub()
    predecessor.successor = successor.request_relayed
    predecessor.hand_over()
    conn = _test_conn("runner-a")
    _register_conn(successor, conn)
    try:
        public_key = _ssh_public_key()
        pin = f"[gitlab.example.org]:2222 {public_key}\n"
        path = tmp_path / "known_hosts"
        path.write_text(pin, encoding="utf-8")
        monkeypatch.setenv(gitssh.SSH_KNOWN_HOSTS_ENV, str(path))
        conversation = json.dumps(
            {
                "operation": "start",
                "command": {
                    "credentials": {"GitSSHHostKeys": {"gitlab.example.org:2222": "identity"}}
                },
            }
        )
        task = _start_request(
            predecessor,
            conn.runner_id,
            models.RunnerWorkspaceRequest(
                operation=constants.RunnerWorkspaceOperationConversationCLI,
                conversation=conversation,
            ),
        )
        got_request = await _answer_once(successor, conn, status=200)
        pins = got_request.git_ssh_known_hosts
        assert pins is not None
        assert pins.entries == pin
        assert pins.read_failed is False
        result = await task
        assert result.status == 200
    finally:
        conn.close()


async def test_runner_workspace_handover_drains_in_flight_requests() -> None:
    predecessor, successor = _quiet_hub(), _quiet_hub()
    predecessor.handover_drain = 3.0
    predecessor.successor = successor.request_relayed
    old = _test_conn("runner-a")
    _register_conn(predecessor, old)

    in_flight = _start_request(
        predecessor,
        "runner-a",
        models.RunnerWorkspaceRequest(run_id="run-a", operation=constants.RunnerWorkspaceOperationTerminal),
    )
    delivered = await asyncio.wait_for(old.send.get(), timeout=3.0)
    assert isinstance(delivered, runner_ws.RunnerControlMessage)
    predecessor.hand_over()
    later = _start_request(
        predecessor,
        "runner-a",
        models.RunnerWorkspaceRequest(run_id="run-a", operation=constants.RunnerWorkspaceOperationTree),
    )
    await asyncio.sleep(0.1)
    assert old.closed() is False
    assert old.send.empty()
    predecessor.resolve_workspace(
        old,
        delivered.request_id,
        models.RunnerWorkspaceResponse(status=200, payload="step-4"),
    )
    got = await asyncio.wait_for(in_flight, timeout=3.0)
    assert got.payload == "step-4"
    await _wait_closed(old)
    moved = _test_conn("runner-a")
    _register_conn(successor, moved)
    try:
        await _answer_once(successor, moved, status=200, payload=[])
        got_later = await later
        assert got_later.payload == []
    finally:
        moved.close()


async def test_runner_workspace_handover_drain_is_bounded() -> None:
    hub = _quiet_hub()
    hub.handover_drain = 0.2
    conn = _test_conn("runner-a")
    _register_conn(hub, conn)
    stuck = _start_request(
        hub,
        "runner-a",
        models.RunnerWorkspaceRequest(operation=constants.RunnerWorkspaceOperationTerminal),
    )
    await asyncio.wait_for(conn.send.get(), timeout=3.0)
    hub.hand_over()
    await _wait_closed(conn)
    with pytest.raises(RunnerWorkspaceUnavailableError):
        await stuck


@pytest.mark.parametrize(
    "operation",
    [
        constants.RunnerWorkspaceOperationCheckpointExport,
        constants.RunnerWorkspaceOperationPrepare,
        constants.RunnerWorkspaceOperationWrite,
        constants.RunnerWorkspaceOperationConversationCLI,
    ],
)
async def test_runner_workspace_cancellation_reaches_executor_only_for_one_shot_requests(
    operation: str,
) -> None:
    hub = _quiet_hub()
    conn = _test_conn("runner-cancel", maxsize=1)
    _register_conn(hub, conn)
    try:
        ctx = asyncio.Event()
        task = asyncio.create_task(
            hub.request_workspace(
                ctx,
                conn.runner_id,
                models.RunnerWorkspaceRequest(operation=operation),
            )
        )
        request = await asyncio.wait_for(conn.send.get(), timeout=3.0)
        assert isinstance(request, runner_ws.RunnerControlMessage)
        want_cancel = operation != constants.RunnerWorkspaceOperationConversationCLI
        if operation == constants.RunnerWorkspaceOperationPrepare:
            await conn.send.put(runner_ws.RunnerControlMessage(type="busy"))
        ctx.set()
        with pytest.raises(runner_ws.RunnerWorkspaceContextCanceledError) as exc_info:
            await asyncio.wait_for(task, timeout=1.0)
        assert isinstance(exc_info.value, runner_ws.RunnerWorkspaceContextCanceledError)
        if operation == constants.RunnerWorkspaceOperationPrepare:
            busy = await asyncio.wait_for(conn.send.get(), timeout=1.0)
            assert isinstance(busy, runner_ws.RunnerControlMessage)
            assert busy.type == "busy"
        if not want_cancel:
            assert conn.send.empty()
        else:
            stop = await asyncio.wait_for(conn.send.get(), timeout=1.0)
            assert isinstance(stop, runner_ws.RunnerControlMessage)
            assert stop.type == "workspace.cancel"
            assert stop.request_id == request.request_id
    finally:
        conn.close()
        if hub._background:
            await asyncio.gather(*list(hub._background), return_exceptions=True)
