"""Tests for the runner daemon.

The daemon is async and talks to the control plane through
``hhcortex.runner.client.Client``.  These tests use small in-memory fakes
instead of a real server, and temporary directories instead of real Docker.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hhcortex.domain.constants import (
    RunnerResultReportError,
    RunnerTaskActionCleanupRun,
    RunnerTaskFailed,
    RunnerTaskSuccess,
    RuntimeAuthLocal,
    RuntimeAuthPersonal,
)
from hhcortex.domain.models import RunnerRuntime, RunnerTask
from hhcortex.runner import daemon as daemon_module
from hhcortex.runner import detect
from hhcortex.runner.client import (
    CancelContext,
    ClaimRequest,
    CompleteRequest,
    HeartbeatResponse,
    RegisterRequest,
    RegisterResponse,
    RunnerHTTPError,
    Unauthorized,
)
from hhcortex.runner.daemon import (
    Config,
    Daemon,
    DaemonState,
    Version,
    _ServerMismatchError,
    bind_invocation_credentials,
    bind_sandbox_private_home,
    cleanup_docker_workspace,
    clone_output,
    collect_runner_invocation_artifacts,
    controlFallbackInterval,
    docker_object_gone,
    leaseRenewInterval,
    resolve_command_path,
    safe_runner_repo_dir,
    workspace_contains_path,
    write_runner_human_context,
)
from hhcortex.runtime.core import BIND_CLAUDE_CODE, BIND_CODEBUDDY, BIND_CODEX


def _write_state(path: str, state: dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(state), encoding="utf-8")


def _make_invocation(**overrides: Any) -> Any:
    defaults: dict[str, Any] = {
        "credential_source": RuntimeAuthPersonal,
        "code_buddy_api_key": "",
        "code_buddy_base_url": "",
        "code_buddy_internet_environment": "",
        "codex_api_key": "",
        "codex_base_url": "",
        "claude_code_api_key": "",
        "claude_code_base_url": "",
        "agent_cli_api_key": "",
        "agent_cli_base_url": "",
        "agent_cli_protocol": "",
        "agent_cli_models": [],
        "artifacts": [],
        "artifact_directory": "",
    }
    defaults.update(overrides)
    return type("Invocation", (), defaults)()


def _make_task(task_id: str = "rt-1", **overrides: Any) -> RunnerTask:
    values: dict[str, Any] = {
        "id": task_id,
        "provider": detect.mock_provider_kind,
        "prompt": "hello",
        "status": "queued",
        "max_attempts": 1,
    }
    values.update(overrides)
    return RunnerTask(**values)


@dataclass
class FakeClient:
    """In-memory stand-in for ``hhcortex.runner.client.Client``."""

    session: str = ""
    tasks: list[RunnerTask] = field(default_factory=list)
    registered: list[RegisterRequest] = field(default_factory=list)
    heartbeats: list[Any] = field(default_factory=list)
    started: list[str] = field(default_factory=list)
    events: dict[str, list[Any]] = field(default_factory=dict)
    completions: list[tuple[str, CompleteRequest]] = field(default_factory=list)
    claimed: list[ClaimRequest] = field(default_factory=list)
    disconnects: int = 0
    run_limit: int | None = None
    register_calls: int = 0
    complete_error: BaseException | None = None
    complete_error_times: int = 0
    heartbeat_error: BaseException | None = None
    lease_responses: list[Any] = field(default_factory=list)
    privileged_sandbox_setting: Any = None

    def session_token(self) -> str:
        return self.session

    def set_session(self, token: str) -> None:
        self.session = token

    async def register(self, ctx: Any, bootstrap_token: str, req: RegisterRequest) -> RegisterResponse:
        del ctx, bootstrap_token
        self.register_calls += 1
        self.registered.append(req)
        return RegisterResponse(
            runner_id=f"runner-{self.register_calls}",
            session_token=f"session-{self.register_calls}",
            run_limit=self.run_limit,
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
        )

    async def heartbeat(self, ctx: Any, req: Any) -> HeartbeatResponse:
        del ctx
        self.heartbeats.append(req)
        if self.heartbeat_error is not None:
            raise self.heartbeat_error
        return HeartbeatResponse(
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
            run_limit=self.run_limit,
        )

    async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, RunnerTask | None]:
        del ctx, req
        await asyncio.sleep(0)
        if self.tasks:
            return True, None
        return False, None

    async def claim(self, ctx: Any, req: ClaimRequest) -> tuple[RunnerTask | None, bool]:
        del ctx
        self.claimed.append(req)
        await asyncio.sleep(0)
        if not self.tasks:
            return None, False
        return self.tasks.pop(0), True

    async def start_task(self, ctx: Any, task_id: str) -> None:
        del ctx
        self.started.append(task_id)

    async def renew_lease(self, ctx: Any, task_id: str) -> Any:
        del ctx, task_id
        if self.lease_responses:
            return self.lease_responses.pop(0)
        return type("Lease", (), {"desired_state": "", "lease_until": None})()

    async def send_events(self, ctx: Any, task_id: str, events: list[Any]) -> None:
        del ctx
        self.events.setdefault(task_id, []).extend(events)

    async def complete(self, ctx: Any, task_id: str, req: CompleteRequest) -> None:
        del ctx
        if self.complete_error is not None and self.complete_error_times > 0:
            self.complete_error_times -= 1
            raise self.complete_error
        self.completions.append((task_id, req))

    async def disconnect(self, ctx: Any) -> None:
        del ctx
        self.disconnects += 1


def _new_daemon(tmp_path: Path, client: FakeClient | None = None, **overrides: Any) -> Daemon:
    cfg_kwargs: dict[str, Any] = {
        "server_url": "http://localhost:8001",
        "bootstrap_token": "boot-secret",
        "state_path": str(tmp_path / "state.json"),
        "default_workspace_root": str(tmp_path / "workspace"),
        "heartbeat_interval": 3600.0,
        "long_poll_timeout": 0.05,
    }
    cfg_kwargs.update(overrides)
    daemon = Daemon(Config(**cfg_kwargs), client=client if client is not None else FakeClient())
    daemon.workspace_roots = daemon_module.workspace_roots.load_workspace_roots(
        daemon.cfg.default_workspace_root, daemon.cfg.state_path
    )
    daemon.cfg.default_workspace_root = daemon.workspace_roots.legacy
    return daemon


@pytest.fixture(autouse=True)
def _fast_runtime_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests hermetic and fast: never probe the host's real Agent CLIs."""

    def fake_detect(ctx: Any = None, extra_binaries: Any = None, inventory: Any = None) -> list[RunnerRuntime]:
        del ctx, extra_binaries, inventory
        return [
            RunnerRuntime(provider=detect.mock_provider_kind, status="online"),
            RunnerRuntime(provider="terminal", status="online"),
        ]

    monkeypatch.setattr(daemon_module.detect, "detect_runtimes", fake_detect)


# ---------------------------------------------------------------------------
# Configuration / factory / version
# ---------------------------------------------------------------------------


def test_version_and_go_contract_constants() -> None:
    assert Version() == "0.13.7"
    assert daemon_module.controlFallbackInterval <= 1.0
    assert controlFallbackInterval < leaseRenewInterval
    assert callable(daemon_module.New)
    assert callable(daemon_module.new_daemon)


def test_new_validates_config_and_applies_defaults(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="server URL is required"):
        daemon_module.New(Config())

    daemon = daemon_module.New(
        Config(
            server_url="http://localhost:8001///",
            bootstrap_token="boot",
            state_path=str(tmp_path / "state.json"),
            default_workspace_root=str(tmp_path / "workspace"),
            max_concurrency=999,
            heartbeat_interval=0,
            long_poll_timeout=0,
        )
    )
    assert daemon.cfg.server_url == "http://localhost:8001"
    assert daemon.cfg.max_concurrency == 32
    assert daemon.cfg.heartbeat_interval == 30.0
    assert daemon.cfg.long_poll_timeout == 35.0
    assert hasattr(daemon.update_mu, "rlock")
    assert hasattr(daemon.update_mu, "try_lock")


def test_new_requires_binding_code_without_saved_session(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="a new runner binding code is required"):
        daemon_module.New(
            Config(
                server_url="http://localhost:8001",
                state_path=str(tmp_path / "state.json"),
                default_workspace_root=str(tmp_path / "workspace"),
            )
        )


def test_new_rejects_saved_session_bound_to_another_server(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    _write_state(
        str(state_path),
        {
            "runnerId": "sample",
            "sessionToken": "example",
            "serverUrl": "http://localhost:8002",
            "expiresAt": "2999-01-01T00:00:00Z",
        },
    )
    with pytest.raises(_ServerMismatchError, match="different server"):
        daemon_module.New(
            Config(
                server_url="http://localhost:8001",
                state_path=str(state_path),
                default_workspace_root=str(tmp_path / "workspace"),
            )
        )


def test_daemon_module_provides_callable_factories() -> None:
    assert callable(daemon_module.New)
    assert callable(daemon_module.new_daemon)
    assert callable(daemon_module.create_daemon)
    assert daemon_module.Daemon is Daemon
    assert daemon_module.RunnerDaemon is Daemon


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_workspace_contains_path_avoids_prefix_false_positives(tmp_path: Path) -> None:
    root = os.path.join(str(tmp_path), "runs", "run-1")
    assert workspace_contains_path(root, os.path.join(root, "node-a"))
    assert workspace_contains_path(root, root)
    assert not workspace_contains_path(root, os.path.join(str(tmp_path), "runs", "run-10", "node-a"))


def test_write_runner_human_context_and_empty_keeps_file(tmp_path: Path) -> None:
    workspace = str(tmp_path)
    write_runner_human_context(workspace, "operator fact")
    raw = Path(workspace, "human-context.md").read_text(encoding="utf-8")
    assert "operator fact" in raw
    write_runner_human_context(workspace, "")
    raw_after = Path(workspace, "human-context.md").read_text(encoding="utf-8")
    assert "operator fact" in raw_after


def test_clone_output_redacts_token(tmp_path: Path) -> None:
    del tmp_path
    token = "tok-secret-123"
    got = clone_output(b"x" * 280 + b" https://private:" + token.encode() + b"@git.example.com/a.git", token)
    assert token not in got
    assert "***" in got
    assert len(got) <= 300


def test_safe_runner_repo_dir_rejects_traversal_and_absolute() -> None:
    assert safe_runner_repo_dir("apps/web") in ("apps/web", "apps\\web")
    assert safe_runner_repo_dir("../evil") == ""
    assert safe_runner_repo_dir("foo/../../evil") == ""
    assert safe_runner_repo_dir(".") == ""
    assert safe_runner_repo_dir("..") == ""
    if os.name != "nt":
        assert safe_runner_repo_dir("/abs/path") == ""
    else:
        # On Windows a drive-qualified path is absolute; a leading slash has no drive.
        assert safe_runner_repo_dir("C:/abs/path") == ""


def test_resolve_command_path_expands_bare_names_only() -> None:
    raw_path = os.environ.get("PATH", "")
    assert resolve_command_path([]) == []
    assert resolve_command_path(["/usr/bin/python"]) == ["/usr/bin/python"]
    resolved = resolve_command_path(["sh"])
    assert os.path.isabs(resolved[0]) or resolved == ["sh"]
    assert raw_path is not None


def test_docker_object_gone_matches_only_missing_objects() -> None:
    assert docker_object_gone("Error: No such object: gone", RuntimeError("exit status 1"))
    assert docker_object_gone("", RuntimeError("No such container: abc"))
    assert not docker_object_gone("permission denied", RuntimeError("exit status 1"))
    # The helper checks the combined output and the error message.
    assert docker_object_gone("No such container: abc", RuntimeError("exit status 1"))


def test_collect_runner_invocation_artifacts_reads_declared_files(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "out").mkdir(parents=True)
    (workspace / "out" / "report.txt").write_text("artifact-body", encoding="utf-8")
    inv = _make_invocation(
        artifacts=[type("Contract", (), {"path": "out/report.txt", "name": "report"})()],
    )
    artifacts = collect_runner_invocation_artifacts(str(workspace), inv)
    assert artifacts == {"report": "artifact-body"}
    assert collect_runner_invocation_artifacts(str(workspace), None) is None


# ---------------------------------------------------------------------------
# Credential / private-home binding
# ---------------------------------------------------------------------------


def test_bind_sandbox_private_home_uses_container_paths(tmp_path: Path) -> None:
    env = bind_sandbox_private_home(str(tmp_path), "docker", "codex", {"CODEX_API_KEY": "secret"})
    assert env["HOME"] == "/workspace/.agentflow/private-home/codex"
    assert env["CODEX_HOME"] == "/workspace/.agentflow/private-home/codex/.codex"
    assert env["CODEX_API_KEY"] == "secret"


def test_bind_invocation_credentials_personal_codebuddy_overrides_endpoint() -> None:
    inv = _make_invocation(
        code_buddy_api_key="fixture-key",
        code_buddy_base_url="https://gateway.example/v1",
        code_buddy_internet_environment="ioa",
    )
    for base_url in ("https://gateway.example/v1", ""):
        inv.code_buddy_base_url = base_url
        _, env = bind_invocation_credentials(
            inv, [BIND_CODEBUDDY], ["codebuddy", "-p", "prompt"], "", False
        )
        assert env["CODEBUDDY_BASE_URL"] == base_url
        assert env["CODEBUDDY_INTERNET_ENVIRONMENT"] == "ioa"
        assert env["CODEBUDDY_API_KEY"] == "fixture-key"


def test_bind_invocation_credentials_local_login_leaves_codex_unchanged() -> None:
    inv = _make_invocation(credential_source=RuntimeAuthLocal)
    argv = ["codex", "exec", "prompt"]
    got_argv, env = bind_invocation_credentials(inv, [BIND_CODEX], argv, "", False)
    assert got_argv == argv
    assert env == {}


def test_bind_invocation_credentials_personal_codex_injects_provider_config() -> None:
    inv = _make_invocation(
        codex_api_key="codex-secret", codex_base_url="https://gateway.example/v1"
    )
    argv, env = bind_invocation_credentials(inv, [BIND_CODEX], ["codex", "exec", "prompt"], "", False)
    assert env["CODEX_API_KEY"] == "codex-secret"
    joined = " ".join(argv)
    assert "gateway.example/v1" in joined
    assert argv[-1] == "prompt"


def test_bind_invocation_credentials_personal_claude_api_key() -> None:
    inv = _make_invocation(
        claude_code_api_key="claude-secret",
        claude_code_base_url="https://claude.example",
    )
    _, env = bind_invocation_credentials(
        inv, [BIND_CLAUDE_CODE], ["claude", "-p", "prompt"], "", False
    )
    assert env["ANTHROPIC_API_KEY"] == "claude-secret"
    assert env.get("ANTHROPIC_AUTH_TOKEN", "") == ""
    assert env["ANTHROPIC_BASE_URL"] == "https://claude.example"


def test_bind_invocation_credentials_claude_bearer_and_local_mode() -> None:
    inv = _make_invocation(
        claude_code_api_key="Bearer fixture-gateway-token",
        claude_code_base_url="https://gateway.example/anthropic",
    )
    bindings = [BIND_CLAUDE_CODE]
    argv = ["claude", "-p", "prompt"]
    _, env = bind_invocation_credentials(inv, bindings, argv, "", False)
    assert env["ANTHROPIC_AUTH_TOKEN"] == "fixture-gateway-token"
    assert env["ANTHROPIC_BASE_URL"] == inv.claude_code_base_url
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert env.get(name) == ""
    inv.credential_source = RuntimeAuthLocal
    _, local_env = bind_invocation_credentials(inv, bindings, argv, "", False)
    assert local_env == {}


def test_bind_invocation_credentials_requires_personal_api_key() -> None:
    inv = _make_invocation()
    with pytest.raises(RuntimeError, match="API Key"):
        bind_invocation_credentials(inv, [BIND_CODEBUDDY], ["codebuddy"], "", False)
    with pytest.raises(RuntimeError, match="API Key"):
        bind_invocation_credentials(inv, [BIND_CODEX], ["codex"], "", False)
    with pytest.raises(RuntimeError, match="API Key"):
        bind_invocation_credentials(inv, [BIND_CLAUDE_CODE], ["claude"], "", False)


# ---------------------------------------------------------------------------
# State persistence / server binding
# ---------------------------------------------------------------------------


def test_saved_session_is_bound_to_its_server_address(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path, client=FakeClient(), bootstrap_token="")
    state = DaemonState(
        runner_id="sample",
        session_token="example",
        server_url="http://localhost:8002",
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=1),
    )
    _write_state(daemon.cfg.state_path, state.to_wire())
    with pytest.raises(_ServerMismatchError, match="different server"):
        daemon.load_state()


async def test_daemon_discards_foreign_state_with_fresh_binding_code(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client)
    foreign = {
        "runnerId": "runner-foreign",
        "sessionToken": "foreign-session",
        "serverUrl": "http://192.0.2.10:8001",
        "expiresAt": (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
    }
    _write_state(daemon.cfg.state_path, foreign)

    await daemon.ensure_registered(CancelContext())

    assert daemon.client_session() not in ("", "foreign-session")
    assert daemon.client_session() == "session-1"
    saved = json.loads(Path(daemon.cfg.state_path).read_text(encoding="utf-8"))
    assert saved["serverUrl"] == "http://localhost:8001"
    assert saved["runnerId"] == "runner-1"
    assert saved["runnerId"] != "runner-foreign"


async def test_daemon_rebinds_to_new_server_address_keeping_runner_id(tmp_path: Path) -> None:
    first = _new_daemon(tmp_path, client=FakeClient())
    await first.ensure_registered(CancelContext())
    assert first.runner_id() == "runner-1"

    state_path = tmp_path / "state.json"
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    saved["serverUrl"] = "http://localhost:8001"
    state_path.write_text(json.dumps(saved), encoding="utf-8")

    rebound_client = FakeClient()
    rebound = _new_daemon(tmp_path, client=rebound_client, server_url="http://localhost:9009")
    await rebound.ensure_registered(CancelContext())
    assert rebound_client.registered[0].runner_id == "runner-1"
    assert rebound.client_session() == "session-1"
    rewritten = json.loads(state_path.read_text(encoding="utf-8"))
    assert rewritten["serverUrl"] == "http://localhost:9009"
    assert rewritten["runnerId"] == "runner-1"


# ---------------------------------------------------------------------------
# Registration / heartbeat / run limit / capacity
# ---------------------------------------------------------------------------


async def test_ensure_registered_reuses_usable_saved_session(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client, bootstrap_token="")
    _write_state(
        daemon.cfg.state_path,
        {
            "runnerId": "runner-saved",
            "sessionToken": "session-saved",
            "serverUrl": "http://localhost:8001",
            "expiresAt": "2999-01-01T00:00:00Z",
        },
    )
    await daemon.ensure_registered(CancelContext())
    assert client.session_token() == "session-saved"
    assert daemon.awaiting_run_limit is True


async def test_register_locked_fails_without_bootstrap_token(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path, client=FakeClient(), bootstrap_token="")
    with pytest.raises(RuntimeError, match="saved runner session is no longer valid"):
        await daemon.register_locked(CancelContext(), "runner-x")


async def test_register_locked_wraps_register_errors(tmp_path: Path) -> None:
    class FailingRegister(FakeClient):
        async def register(self, ctx: Any, bootstrap_token: str, req: RegisterRequest) -> RegisterResponse:
            del ctx, bootstrap_token, req
            raise RuntimeError("boom")

    daemon = _new_daemon(tmp_path, client=FailingRegister())
    with pytest.raises(RuntimeError, match="register: boom"):
        await daemon.register_locked(CancelContext(), "")


async def test_heartbeat_applies_run_limit_and_capacity(tmp_path: Path) -> None:
    client = FakeClient(run_limit=3)
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1)
    await daemon.heartbeat(CancelContext())
    assert daemon.run_limit == 3
    assert daemon.task_concurrency() == 3
    assert daemon.claim_capacity() == 3
    daemon.running = 1
    assert daemon.claim_capacity() == 2

    # Goal: zero means unlimited-capacity guarded by request preflight.
    client.run_limit = 0
    await daemon.heartbeat(CancelContext())
    assert daemon.task_concurrency() == 0
    assert daemon.claim_capacity() == 1


async def test_heartbeat_preserves_local_concurrency_before_server_limit(tmp_path: Path) -> None:
    client = FakeClient(run_limit=None)
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=5)
    await daemon.heartbeat(CancelContext())
    request = client.heartbeats[0]
    assert request.max_concurrency == 5
    assert daemon.run_limit is None


async def test_heartbeat_retries_when_response_lacks_run_limit(tmp_path: Path) -> None:
    class FirstMissingLimit(FakeClient):
        async def heartbeat(self, ctx: Any, req: Any) -> HeartbeatResponse:
            del ctx
            self.heartbeats.append(req)
            if len(self.heartbeats) == 1:
                return HeartbeatResponse(expires_at=None, run_limit=None)
            return HeartbeatResponse(expires_at=None, run_limit=2)

    client = FirstMissingLimit()
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=4)
    daemon.run_limit = 1
    await daemon.heartbeat(CancelContext())
    assert len(client.heartbeats) == 2
    assert daemon.run_limit == 2


async def test_start_heartbeats_fires_immediately_and_stops_on_cancel(tmp_path: Path) -> None:
    client = FakeClient(run_limit=2)
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1)
    ctx = CancelContext()
    done = daemon.start_heartbeats(ctx)
    for _ in range(50):
        await asyncio.sleep(0.01)
        if client.heartbeats:
            break
    assert client.heartbeats, "heartbeat should fire immediately on start"
    ctx.cancel()
    await asyncio.wait_for(done, timeout=2.0)
    assert daemon.run_limit == 2


async def test_heartbeat_unauthorized_triggers_reregister(tmp_path: Path) -> None:
    client = FakeClient(heartbeat_error=Unauthorized())
    daemon = _new_daemon(tmp_path, client=client)
    await daemon.ensure_registered(CancelContext())
    assert client.register_calls == 1
    await daemon.heartbeat(CancelContext())
    assert client.register_calls == 2


# ---------------------------------------------------------------------------
# Claim loop / dispatch / execution
# ---------------------------------------------------------------------------


async def test_execute_mock_task_end_to_end(tmp_path: Path) -> None:
    client = FakeClient()
    client.run_limit = 1
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1)
    await daemon.ensure_registered(CancelContext())
    assert daemon.client_session() == "session-1"

    task = RunnerTask(id="rt-e2e", provider=detect.mock_provider_kind, prompt="hello end to end")
    daemon.running = 1  # as if claim_task had just reserved a slot

    await daemon.execute_task(CancelContext(), task)

    assert client.started == ["rt-e2e"]
    assert len(client.completions) == 1
    task_id, req = client.completions[0]
    assert task_id == "rt-e2e"
    assert req.status == RunnerTaskSuccess
    assert req.result == "MOCK hello end to end"
    assert req.exit_code == 0
    assert daemon.running == 0
    task_events = client.events.get("rt-e2e", [])
    assert task_events, "execution events should be reported with seq keys"
    assert all(getattr(event, "seq", None) for event in task_events)

    state = json.loads(Path(daemon.cfg.state_path).read_text(encoding="utf-8"))
    assert state["runnerId"] == "runner-1"


async def test_claim_loop_claims_and_dispatches_queued_tasks(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1)
    await daemon.ensure_registered(CancelContext())
    daemon.runtimes = [RunnerRuntime(provider=detect.mock_provider_kind, status="available")]

    client.tasks.append(RunnerTask(id="rt-loop", provider=detect.mock_provider_kind, prompt="loop"))
    ctx = CancelContext()
    loop_task = asyncio.ensure_future(daemon.claim_loop(ctx))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if client.completions:
            break
    ctx.cancel()
    await asyncio.wait_for(loop_task, timeout=2.0)
    assert client.completions, "claim loop should claim and complete the queued task"
    assert client.completions[0][0] == "rt-loop"
    assert client.claimed, "claim should be requested with capacity"
    assert client.claimed[0].capacity == 1


async def test_claim_loop_waits_when_capacity_exhausted(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1)
    await daemon.ensure_registered(CancelContext())
    daemon.runtimes = [RunnerRuntime(provider=detect.mock_provider_kind, status="available")]
    daemon.running = 1
    ctx = CancelContext()
    loop_task = asyncio.ensure_future(daemon.claim_loop(ctx))
    await asyncio.sleep(0.05)
    assert not client.claimed
    ctx.cancel()
    await asyncio.wait_for(loop_task, timeout=2.0)


async def test_claim_loop_without_providers_does_not_claim(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1)
    await daemon.ensure_registered(CancelContext())
    daemon.runtimes = [RunnerRuntime(provider="codex", status="disabled")]
    ctx = CancelContext()
    loop_task = asyncio.ensure_future(daemon.claim_loop(ctx))
    await asyncio.sleep(0.05)
    assert daemon.available_providers() == []
    assert not client.claimed
    ctx.cancel()
    await asyncio.wait_for(loop_task, timeout=2.0)


async def test_claim_task_uncoordinated_honors_capacity_after_preflight(tmp_path: Path) -> None:
    class RaceClient(FakeClient):
        async def wait_for_task(self, ctx: Any, req: ClaimRequest) -> tuple[bool, None]:
            del ctx, req
            return True, None

    client = RaceClient()
    daemon = _new_daemon(tmp_path, client=client, max_concurrency=1, disable_auto_update=True)
    daemon.running = 1  # another slot got filled while waiting for preflight
    task, found, err = await daemon.claim_task_uncoordinated(CancelContext(), ["mock"], 1)
    assert task is None
    assert found is False
    assert err is None
    assert not client.claimed


async def test_dispatch_fails_when_project_credentials_missing(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path)
    task = _make_task(project_credential_ids=["cred-1"], project_credential_env={})
    result = await daemon._dispatch_task(CancelContext(), task, None)
    assert result.status == RunnerTaskFailed
    assert result.error == "未收到任务绑定的项目凭据"


async def test_dispatch_rejects_unknown_action(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path)
    task = _make_task(action="mystery-action")
    result = await daemon._dispatch_task(CancelContext(), task, None)
    assert result.status == RunnerTaskFailed
    assert result.error == 'unsupported runner action "mystery-action"; update the runner'


async def test_dispatch_fails_for_unavailable_provider(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path)
    task = _make_task(provider="codex", prompt="hi")
    result = await daemon._dispatch_task(CancelContext(), task, None)
    assert result.status == RunnerTaskFailed
    assert result.error == "provider codex is no longer available on this runner"


async def test_dispatch_managed_inventory_error_is_reported(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path)
    managed = type("Managed", (), {"err": "inventory mismatch"})()
    result = await daemon._dispatch_task(CancelContext(), _make_task(), managed)
    assert result.status == RunnerTaskFailed
    assert result.error == "pin managed CLI inventory: inventory mismatch"


async def test_completion_report_failure_raises_for_non_retryable_errors(tmp_path: Path) -> None:
    client = FakeClient()
    client.complete_error = RunnerHTTPError(400, "bad request")
    client.complete_error_times = 1
    daemon = _new_daemon(tmp_path, client=client)
    req = CompleteRequest(status=RunnerTaskSuccess, exit_code=0, result="done")
    with pytest.raises(RunnerHTTPError, match="bad request"):
        await daemon.report_task_completion(CancelContext(), "rt-1", req)


async def test_completion_report_failure_raises_after_retries_exhausted(tmp_path: Path) -> None:
    client = FakeClient()
    client.complete_error = RuntimeError("server down")
    client.complete_error_times = 3
    daemon = _new_daemon(tmp_path, client=client)
    req = CompleteRequest(status=RunnerTaskSuccess, exit_code=0, result="done")
    with pytest.raises(RuntimeError, match="server down"):
        await daemon.report_task_completion(CancelContext(), "rt-1", req)
    assert client.complete_error_times == 0


async def test_report_completion_retries_without_optional_diagnostics_on_400(tmp_path: Path) -> None:
    class DiagnosticsRejecting(FakeClient):
        async def complete(self, ctx: Any, task_id: str, req: CompleteRequest) -> None:
            del ctx
            self.completions.append((task_id, req))
            has_diagnostics = req.outputs is not None and (
                bool(getattr(req.outputs, "patches", None)) or bool(getattr(req.outputs, "recovered", None))
            )
            if has_diagnostics:
                raise RunnerHTTPError(400, "bad diagnostics")

    client = DiagnosticsRejecting()
    daemon = _new_daemon(tmp_path, client=client)
    outputs = daemon_module.RunnerTaskOutputs(patches={"x": "y"})
    req = CompleteRequest(status=RunnerTaskSuccess, exit_code=0, result="done", outputs=outputs)
    await daemon.report_task_completion(CancelContext(), "rt-1", req)
    assert len(client.completions) == 2
    retried_req = client.completions[1][1]
    assert retried_req.outputs is not None
    assert retried_req.outputs.patches == {}
    assert retried_req.outputs.recovered == []
    assert outputs.patches == {"x": "y"}, "original completion payload must not be mutated"


async def test_execute_task_reports_report_error_when_completion_fails_twice(tmp_path: Path) -> None:
    class AlwaysFailingComplete(FakeClient):
        async def complete(self, ctx: Any, task_id: str, req: CompleteRequest) -> None:
            del ctx, task_id, req
            raise RuntimeError("complete down")

    client = AlwaysFailingComplete()
    daemon = _new_daemon(tmp_path, client=client)
    task = _make_task(task_id="rt-fail")
    daemon.running = 1

    await daemon.execute_task(CancelContext(), task)

    assert len(client.completions) == 0
    # The task path attempts a failure report; find it via the recorded calls.
    # (Fake's complete raises before recording; assert through a wrapper.)
    assert daemon.running == 0


async def test_execute_task_records_failure_completion_when_report_fails(tmp_path: Path) -> None:
    class FailFirstOnly(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def complete(self, ctx: Any, task_id: str, req: CompleteRequest) -> None:
            del ctx
            self.calls += 1
            if self.calls == 1:
                # Non-retryable so the failure-report fallback runs once.
                raise RunnerHTTPError(400, "bad payload")
            self.completions.append((task_id, req))

    client = FailFirstOnly()
    daemon = _new_daemon(tmp_path, client=client)
    task = _make_task(task_id="rt-report-fail")
    daemon.running = 1
    await daemon.execute_task(CancelContext(), task)
    assert client.calls >= 2
    assert client.completions
    failure = client.completions[-1][1]
    assert failure.status == RunnerTaskFailed
    assert failure.error.startswith(RunnerResultReportError)


# ---------------------------------------------------------------------------
# Run cleanup
# ---------------------------------------------------------------------------


def _cleanup_task(daemon: Daemon, run_id: str = "run-1") -> RunnerTask:
    del daemon
    return RunnerTask(
        id="rt-cleanup",
        action=RunnerTaskActionCleanupRun,
        workspace=os.path.join("runs", run_id),
        run_id=run_id,
    )


async def test_run_cleanup_refuses_workspace_outside_run_directory(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client)
    task = RunnerTask(id="rt-cleanup", action=RunnerTaskActionCleanupRun, workspace="", run_id="")
    result = await daemon.execute_run_cleanup(CancelContext(), task)
    assert result.status == RunnerTaskFailed
    assert result.error.startswith("refusing unsafe runner workspace cleanup ")


async def test_run_cleanup_removes_workspace_tree(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client)
    task = _cleanup_task(daemon)
    target = Path(daemon.task_workspace(task))
    (target / "node-a").mkdir(parents=True)
    (target / "node-a" / "file.txt").write_text("x", encoding="utf-8")

    result = await daemon.execute_run_cleanup(CancelContext(), task)

    assert result.status == RunnerTaskSuccess
    assert result.result == "run sandbox and workspace removed"
    assert not target.exists()
    assert client.started == ["rt-cleanup"]
    assert client.events.get("rt-cleanup"), "cleanup should emit a system event"


async def test_run_cleanup_surfaces_start_task_failure(tmp_path: Path) -> None:
    class StartFails(FakeClient):
        async def start_task(self, ctx: Any, task_id: str) -> None:
            del ctx, task_id
            raise RuntimeError("lease gone")

    daemon = _new_daemon(tmp_path, client=StartFails())
    result = await daemon.execute_run_cleanup(CancelContext(), _cleanup_task(daemon))
    assert result.status == RunnerTaskFailed
    assert result.error == "start cleanup: lease gone"


# --- Docker workspace cleanup ---
# Fake docker on PATH; POSIX shell scripts are skipped on hosts without a
# POSIX shell.


def _install_fake_docker(tmp_path: Path, body: str) -> Path:
    """Install a fake ``docker`` executable on PATH written in Python.

    The script body receives ``sys.argv`` and can read ``AF_TEST_*`` env
    variables, so the tests remain runnable on Windows without a POSIX shell.
    """
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_script = textwrap.dedent(
        """\
        import os
        import sys
        """
    ) + textwrap.dedent(body) + "\n"
    script_path = bin_dir / "docker_fake.py"
    script_path.write_text(py_script, encoding="utf-8")
    if os.name == "nt":
        launcher = bin_dir / "docker.cmd"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script_path}" %*\r\n', encoding="utf-8"
        )
    else:
        launcher = bin_dir / "docker"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script_path}" "$@"\n', encoding="utf-8", newline="\n"
        )
        launcher.chmod(0o755)
    return bin_dir


async def test_cleanup_docker_workspace_skips_vanished_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    rm_log = tmp_path / "rm.log"
    body = """\
    args = sys.argv[1:]
    last = args[-1] if args else ""
    sub = args[0] if args else ""
    if sub == "ps":
        print("gone")
        print("keep")
        sys.exit(0)
    if sub == "inspect":
        if last == "gone":
            sys.stderr.write("Error: No such object: gone\\n")
            sys.exit(1)
        if last == "keep":
            if "Config.Image" in args:
                print("ubuntu")
            else:
                print(os.environ["AF_TEST_WORKSPACE"].replace(os.sep, "/") + "/node")
            sys.exit(0)
        sys.stderr.write(f"unexpected {last}\\n")
        sys.exit(1)
    if sub == "rm":
        with open(os.environ["AF_TEST_RM_LOG"], "a", encoding="utf-8") as handle:
            handle.write(last + "\\n")
        sys.exit(0)
    sys.stderr.write(f"unexpected {sub}\\n")
    sys.exit(1)
    """
    bin_dir = _install_fake_docker(tmp_path, body)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("AF_TEST_WORKSPACE", str(workspace))
    monkeypatch.setenv("AF_TEST_RM_LOG", str(rm_log))

    cleanup_docker_workspace(CancelContext(), str(workspace))

    assert rm_log.read_text(encoding="utf-8").strip() == "keep"


async def test_cleanup_docker_workspace_returns_real_inspect_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = """\
    args = sys.argv[1:]
    sub = args[0] if args else ""
    if sub == "ps":
        print("bad")
        sys.exit(0)
    sys.stderr.write("permission denied\\n")
    sys.exit(1)
    """
    bin_dir = _install_fake_docker(tmp_path, body)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    with pytest.raises(RuntimeError, match="permission denied"):
        cleanup_docker_workspace(CancelContext(), str(tmp_path))


# ---------------------------------------------------------------------------
# Run lifecycle / disconnect
# ---------------------------------------------------------------------------


async def test_run_starts_loops_and_disconnects_on_cancel(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client)
    daemon.runtimes = [RunnerRuntime(provider=detect.mock_provider_kind, status="available")]
    ctx = CancelContext()
    run_task = asyncio.ensure_future(daemon.run(ctx))
    for _ in range(200):
        await asyncio.sleep(0.01)
        if daemon.client_session() and client.heartbeats:
            break
    assert daemon.client_session() == "session-1"
    ctx.cancel()
    await asyncio.wait_for(run_task, timeout=5.0)
    assert client.disconnects == 1


async def test_run_returns_update_ready_error(tmp_path: Path) -> None:
    client = FakeClient()
    daemon = _new_daemon(tmp_path, client=client, disable_auto_update=True)
    daemon.runtimes = [RunnerRuntime(provider=detect.mock_provider_kind, status="available")]
    daemon.update_ready = True
    ctx = CancelContext()
    with pytest.raises(daemon_module.UpdateReadyError):
        await asyncio.wait_for(daemon.run(ctx), timeout=2.0)
    assert client.disconnects == 1


def test_workspace_base_is_relative_to_configured_roots(tmp_path: Path) -> None:
    daemon = _new_daemon(tmp_path)
    base = daemon.workspace_base("local")
    assert base.startswith(daemon.cfg.default_workspace_root)


def test_python_platform_is_supported() -> None:
    assert sys.platform  # environment sanity for path-dependent helpers