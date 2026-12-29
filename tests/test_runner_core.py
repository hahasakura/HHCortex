"""Tests for runner helper modules."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain.constants import (
    RunKindWorkspace,
    RunnerTaskDesiredCancel,
    RunnerWorkspaceLayoutShared,
    RunnerWorkspaceOperationArtifacts,
    RunnerWorkspaceOperationCheckpoint,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointStatus,
    RunnerWorkspaceOperationRestore,
    RunnerWorkspaceOperationWrite,
    RuntimeStatusOnline,
    WorkspaceErrorBusy,
    WorkspaceErrorMissing,
)
from hhcortex.domain.models import (
    RunnerInputFile,
    RunnerInvocation,
    RunnerRepository,
    RunnerSandboxSpec,
    RunnerTask,
    RunnerToolResponse,
    RunnerWorkspaceRequest,
    SandboxProfile,
    WorkspaceArtifactFile,
    WorkspaceCheckpointTransfer,
)
from hhcortex.runner import control as control_module
from hhcortex.runner import daemon as daemon_module
from hhcortex.runner import detect, run_sandbox, task_lease
from hhcortex.runner.client import CancelContext, RenewResponse, TaskLeaseLost, Unauthorized
from hhcortex.runner.conversation import lock_conversation_workspace
from hhcortex.runner.daemon import Config, Daemon
from hhcortex.runner.exec import is_benign_stream_close
from hhcortex.runner.outputs import (
    collect_task_outputs,
    maxArtifactUploadBytes,
    patch_inventory_dirs,
    prepare_invocation_workspace,
    read_output_files,
)
from hhcortex.runner.workspace_edit_gate import (
    is_workspace_busy_error,
    request_gate,
    request_gate_key,
)
from hhcortex.runtime.workspace_edit import workspace_content_sha


def _bare_daemon(root: str = "") -> Daemon:
    return Daemon(Config(default_workspace_root=root), client=SimpleNamespace(privileged_sandbox_setting=None))


# --- Runtime spec detection ---


def test_runtime_provider_specs_defaults_only() -> None:
    specs = detect.runtime_provider_specs(None)
    assert len(specs) == len(detect.default_providers)
    for got, want in zip(specs, detect.default_providers):
        assert got.kind == want.kind
        assert got.binary == want.binary


def test_runtime_provider_specs_appends_sorted_extra_kinds() -> None:
    specs = detect.runtime_provider_specs(
        {"zeta": "/opt/zeta", "alpha": "/opt/alpha", "claude-code": "/opt/claude"}
    )
    assert len(specs) == len(detect.default_providers) + 2
    for got, want in zip(specs, detect.default_providers):
        # An extra binary for a default kind is an override applied later,
        # not a replacement of the default spec.
        assert got.kind == want.kind
        assert got.binary == want.binary
    extra = specs[len(detect.default_providers) :]
    assert [(spec.kind, spec.binary) for spec in extra] == [("alpha", "/opt/alpha"), ("zeta", "/opt/zeta")]


def test_builtin_runtimes() -> None:
    got = detect.builtin_runtimes()
    assert len(got) == 2
    wanted = [
        (detect.mock_provider_kind, "non_interactive"),
        (detect.terminal_provider_kind, "terminal"),
    ]
    for runtime, (provider, capability) in zip(got, wanted):
        assert runtime.provider == provider
        assert runtime.binary_path == "(builtin)"
        assert runtime.status == RuntimeStatusOnline
        assert list(runtime.capabilities) == [capability]


def test_detect_runtimes_starts_with_builtin_runtimes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    path = tmp_path / "path"
    path.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PATH", str(path))
    got = detect.detect_runtimes(None, None, None)
    assert len(got) >= 2
    assert got[0].provider == detect.mock_provider_kind
    assert got[1].provider == detect.terminal_provider_kind


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
def test_detect_zcode_probes_with_its_own_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def probe(name: str, script: str) -> Any:
        home = tmp_path / name
        bin_dir = home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        binary = bin_dir / "zcode"
        binary.write_text(script, encoding="utf-8")
        binary.chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        for runtime in detect.detect_runtimes(None, None, None):
            if runtime.provider == "zcode":
                return runtime
        return None

    runtime = probe(
        "official",
        '#!/bin/sh\n[ "$*" = "--output-format stream-json --mode yolo --version" ] && echo 0.17.1 && exit 0\nexit 1\n',
    )
    assert runtime is not None
    assert runtime.version == "0.17.1"
    assert runtime.status == RuntimeStatusOnline

    # A same-named CLI that rejects the flags is not reported.
    assert (
        probe(
            "incompatible",
            '#!/bin/sh\n[ "$*" = "--version" ] && echo 1.0.0 && exit 0\necho unknown option >&2\nexit 1\n',
        )
        is None
    )


# --- Runner exec ---


def test_is_benign_stream_close() -> None:
    assert is_benign_stream_close(OSError(9, "Bad file descriptor"))
    assert is_benign_stream_close(BrokenPipeError("closed pipe"))
    assert is_benign_stream_close(OSError("read |0: file already closed"))
    assert not is_benign_stream_close(OSError("read timeout"))


# --- Conversation gate lock ---


class _Gate:
    """Minimal sync.RWMutex facade: lock_conversation_workspace only needs try_lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def lock(self) -> None:
        self._lock.acquire()

    def unlock(self) -> None:
        self._lock.release()

    def try_lock(self) -> bool:
        return self._lock.acquire(blocking=False)


async def test_conversation_waits_for_preempted_export_before_starting() -> None:
    gate = _Gate()
    gate.lock()  # a previously queued export acquired the gate after the API probe
    started = asyncio.Event()

    async def start() -> None:
        await lock_conversation_workspace(None, gate, timeout=1.0)
        started.set()

    task = asyncio.create_task(start())
    await asyncio.sleep(0.05)
    assert not started.is_set(), "start did not wait for the old export"

    gate.unlock()  # cancellation of the old background save releases it
    await asyncio.wait_for(task, timeout=1.0)
    assert started.is_set()
    gate.unlock()


async def test_conversation_gate_wait_honors_cancellation_and_busy() -> None:
    gate = _Gate()
    gate.lock()
    try:
        cancelled = CancelContext(None)
        cancelled.cancel()
        with pytest.raises(RuntimeError):
            await lock_conversation_workspace(cancelled, gate, timeout=1.0)

        with pytest.raises(Exception) as excinfo:
            await lock_conversation_workspace(None, gate, timeout=0.12)
        assert is_workspace_busy_error(excinfo.value)
    finally:
        gate.unlock()

    # Failed waits must not leave the gate locked.
    await lock_conversation_workspace(None, gate, timeout=0.5)
    assert gate.try_lock() is False
    gate.unlock()


# --- Conversation control ---


def _replying_writer(daemon: Daemon, response: RunnerToolResponse, sent: list[Any]):
    def write(message: Any) -> None:
        sent.append(message)
        daemon.deliver_conversation_reply(message.request_id, response)

    return write


async def test_forward_conversation_tool_returns_reply_body() -> None:
    daemon = _bare_daemon()
    sent: list[Any] = []
    write = _replying_writer(daemon, RunnerToolResponse(body='{"ok":true}'), sent)
    body = await control_module.forward_conversation_tool(
        daemon, None, None, write, "fixture-token", '{"method":"ping"}'
    )
    assert body == '{"ok":true}'
    assert len(sent) == 1
    message = sent[0]
    assert message.type == "agent_tool.request"
    assert message.request_id != ""
    assert message.tool_request is not None
    assert message.tool_request.token == "fixture-token"
    assert message.tool_request.body == '{"method":"ping"}'
    assert len(daemon.conversation_replies) == 0


async def test_forward_conversation_tool_returns_reply_error() -> None:
    daemon = _bare_daemon()
    sent: list[Any] = []
    write = _replying_writer(daemon, RunnerToolResponse(error="tool denied"), sent)
    with pytest.raises(RuntimeError, match="tool denied"):
        await control_module.forward_conversation_tool(daemon, None, None, write, "token", None)
    assert len(daemon.conversation_replies) == 0


async def test_forward_conversation_tool_returns_write_error() -> None:
    daemon = _bare_daemon()
    write_err = OSError("socket closed")

    def write(_message: Any) -> BaseException:
        return write_err

    with pytest.raises(OSError) as excinfo:
        await control_module.forward_conversation_tool(daemon, None, None, write, "token", None)
    assert excinfo.value is write_err
    assert len(daemon.conversation_replies) == 0


async def test_forward_conversation_tool_stops_on_caller_or_connection_cancel() -> None:
    for name, (conn_ctx, call_ctx) in {
        "caller": (None, CancelContext(None)),
        "connection": (CancelContext(None), None),
    }.items():
        if call_ctx is not None:
            call_ctx.cancel()
        if conn_ctx is not None:
            conn_ctx.cancel()
        daemon = _bare_daemon()
        with pytest.raises(RuntimeError, match="context canceled"):
            await control_module.forward_conversation_tool(
                daemon, conn_ctx, call_ctx, lambda _message: None, "token", None
            )
        assert len(daemon.conversation_replies) == 0, name


async def test_forward_conversation_tool_cancels_the_sent_request() -> None:
    daemon = _bare_daemon()
    call_ctx = CancelContext(None)
    sent: list[Any] = []

    def write(message: Any) -> None:
        sent.append(message)
        call_ctx.cancel()

    with pytest.raises(RuntimeError, match="context canceled"):
        await control_module.forward_conversation_tool(daemon, None, call_ctx, write, "fixture-token", None)

    assert len(sent) == 2
    request, cancelled = sent[0], sent[1]
    assert request.tool_request is not None
    assert request.tool_request.supports_cancel is True
    assert cancelled.type == "agent_tool.cancel"
    assert cancelled.request_id == request.request_id
    assert cancelled.tool_request is None
    assert len(daemon.conversation_replies) == 0


def test_deliver_conversation_reply_ignores_unknown_and_duplicate_replies() -> None:
    daemon = _bare_daemon()
    daemon.deliver_conversation_reply("missing", RunnerToolResponse(body="1"))

    async def scenario() -> None:
        reply: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        daemon.conversation_replies["tool-1"] = reply
        daemon.deliver_conversation_reply("tool-1", RunnerToolResponse(body='"first"'))
        daemon.deliver_conversation_reply("tool-1", RunnerToolResponse(body='"second"'))
        got = await reply
        assert got.body == '"first"'

    asyncio.run(scenario())


# --- Conversation process guard ---


async def test_conversation_process_rejects_invalid_requests(tmp_path: Path) -> None:
    key = "a" * 64
    cases = [
        ("malformed body", True, RunnerWorkspaceRequest(conversation="{"), "invalid conversation process request"),
        (
            "short key",
            True,
            RunnerWorkspaceRequest(
                conversation=json.dumps({"operation": "prepare", "sessionKey": "abc"})
            ),
            "invalid conversation process request",
        ),
        (
            "traversal key",
            True,
            RunnerWorkspaceRequest(
                conversation=json.dumps({"operation": "prepare", "sessionKey": "../" + key[3:]})
            ),
            "invalid conversation process request",
        ),
        (
            "upper-case key",
            True,
            RunnerWorkspaceRequest(
                conversation=json.dumps({"operation": "prepare", "sessionKey": "A" * 64})
            ),
            "invalid conversation process request",
        ),
        (
            "invalid run id",
            True,
            RunnerWorkspaceRequest(
                run_id="..",
                conversation=json.dumps({"operation": "prepare", "sessionKey": key}),
            ),
            "invalid run id",
        ),
        (
            "run without sandbox",
            True,
            RunnerWorkspaceRequest(
                run_id="run-1",
                conversation=json.dumps({"operation": "prepare", "sessionKey": key}),
            ),
            "只支持 Docker 或 native",
        ),
        (
            "non-docker sandbox",
            True,
            RunnerWorkspaceRequest(
                run_id="run-1",
                sandbox=RunnerSandboxSpec(profile=SandboxProfile(driver="process")),
                conversation=json.dumps({"operation": "prepare", "sessionKey": key}),
            ),
            "只支持 Docker 或 native",
        ),
        (
            "no control channel",
            False,
            RunnerWorkspaceRequest(
                conversation=json.dumps({"operation": "prepare", "sessionKey": key})
            ),
            "control channel unavailable",
        ),
    ]
    for name, forward, request, want in cases:
        root = tmp_path / name.replace(" ", "-")
        root.mkdir()
        daemon = _bare_daemon(str(root))
        if forward:
            async def _forward(ctx: Any, token: str, body: Any) -> None:
                return None

            daemon.conversation_forward = _forward
        got = await daemon.conversation_process(None, request)
        assert got.status == 400, name
        assert want in got.error, name
        assert not (root / ".conversations").exists(), name


async def test_conversation_process_prepares_native_root_under_workspace_root(tmp_path: Path) -> None:
    key = "0123456789abcdef" * 4
    root = tmp_path / "root"
    root.mkdir()
    daemon = _bare_daemon(str(root))

    async def _forward(ctx: Any, token: str, body: Any) -> None:
        return None

    daemon.conversation_forward = _forward
    request = RunnerWorkspaceRequest(conversation=json.dumps({"operation": "prepare", "sessionKey": key}))
    got = await daemon.conversation_process(None, request)
    assert got.status == 200, got.error
    payload = got.payload if isinstance(got.payload, dict) else json.loads(str(got.payload))
    want = os.path.join(str(root), ".conversations", key)
    assert payload["root"] == want
    for directory in ("home/tmp", "ws"):
        assert os.path.isdir(os.path.join(want, *directory.split("/")))

    skill_link = "home/.agents/skills/alias"
    link = os.path.join(want, *skill_link.split("/"))
    os.makedirs(os.path.dirname(link), mode=0o700, exist_ok=True)
    try:
        os.symlink("sample-skill", link)
    except (OSError, NotImplementedError):
        return
    got = await daemon.conversation_process(None, request)
    assert got.status == 200
    payload = got.payload if isinstance(got.payload, dict) else json.loads(str(got.payload))
    assert payload.get("removedSkillLinks") == [skill_link]

    protected = os.path.join(want, "current-mcp.json")
    try:
        os.symlink(link, protected)
    except (OSError, NotImplementedError):
        return
    got = await daemon.conversation_process(None, request)
    assert got.code == "conversation_state"
    assert "current-mcp.json" in got.error
    assert "不支持符号链" in got.error
    assert want not in got.error


# --- Node outputs ---


def test_prepare_invocation_workspace_writes_inputs_and_clears_gate_result(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    gate = ".agentflow/gate-results/review/attempt-1.json"
    gate_path = workspace.joinpath(*gate.split("/"))
    gate_path.parent.mkdir(parents=True)
    gate_path.write_text('{"decision":"pass"}', encoding="utf-8")
    inv = RunnerInvocation(
        gate_result_path=gate,
        inputs=[RunnerInputFile(path=".agentflow/inputs/plan/plan.md", content="v1")],
    )
    prepare_invocation_workspace(str(workspace), inv)
    assert not gate_path.exists(), "stale gate result survived"
    inv.inputs[0].content = "v2"
    prepare_invocation_workspace(str(workspace), inv)
    got = (workspace / ".agentflow/inputs/plan/plan.md").read_text(encoding="utf-8")
    assert got == "v2"
    for bad in ("../escape.md", ".agentflow/other/x.md", "/etc/passwd"):
        with pytest.raises(ValueError):
            prepare_invocation_workspace(
                str(workspace), RunnerInvocation(inputs=[RunnerInputFile(path=bad)])
            )


async def test_collect_task_outputs_reports_only_regular_files_inside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "secret"
    outside.write_text("secret", encoding="utf-8")
    link = workspace / "link.md"
    linked = True
    try:
        os.symlink(str(outside), str(link))
    except (OSError, NotImplementedError):
        linked = False
    (workspace / "report.md").write_text("ok", encoding="utf-8")
    (workspace / "big.md").write_bytes(b"x" * (maxArtifactUploadBytes + 1))
    nested = workspace / "nested" / "deep"
    nested.mkdir(parents=True)
    (nested / "misplaced.md").write_text("found", encoding="utf-8")
    inv = RunnerInvocation(
        report_outputs=True,
        recover_outputs=True,
        output_files=["report.md", "link.md", "big.md", "missing.md", "misplaced.md", "../outside.md"],
    )
    out = await collect_task_outputs(str(workspace), inv)
    assert out is not None
    assert out.files.get("report.md") == "ok"
    if linked:
        assert "link.md" not in out.files
    assert list(out.too_large or []) == ["big.md"]
    assert out.files.get("misplaced.md") == "found"
    assert len(out.recovered) == 1
    assert "nested/deep/misplaced.md" in out.recovered[0]
    assert out.facts is not None
    assert await collect_task_outputs(str(workspace), RunnerInvocation()) is None


def test_read_output_files_keeps_nil_when_nothing_qualifies(tmp_path: Path) -> None:
    files, too_large = read_output_files(str(tmp_path), ["missing.md", "../outside.md"])
    assert files is None
    assert too_large is None


def test_patch_inventory_dirs_defaults_to_workspace_root() -> None:
    for inv in (None, RunnerInvocation()):
        assert patch_inventory_dirs(inv) == [""]


def test_patch_inventory_dirs_lists_repository_checkouts() -> None:
    single = RunnerInvocation(repository=RunnerRepository(dir="app"))
    assert patch_inventory_dirs(single) == ["app"]
    multi = RunnerInvocation(
        repositories=[
            RunnerRepository(dir="repos/api"),
            RunnerRepository(dir="../escape"),
            RunnerRepository(dir=" "),
        ]
    )
    assert patch_inventory_dirs(multi) == ["repos/api", "", ""]


# --- Workspace gate ownership ---


def test_workspace_gate_is_keyed_by_workspace_owner(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    child = RunnerTask(id="child-task", run_id="child", workspace="runs/parent/workspace")
    assert daemon.task_gate_key(child) == "parent"
    legacy = RunnerTask(id="legacy-task", run_id="legacy", workspace="runs/legacy/node-a")
    assert daemon.task_gate_key(legacy) == "legacy"
    assert daemon.task_gate_key(RunnerTask(id="loose", run_id="loose")) == "loose"
    child_request = RunnerWorkspaceRequest(
        run_id="child", workspace_run_id="parent", workspace_layout=RunnerWorkspaceLayoutShared
    )
    assert request_gate(daemon, child_request) is daemon.workspace_gate("parent")
    legacy_request = RunnerWorkspaceRequest(run_id="legacy", workspace_run_id="ignored")
    assert request_gate_key(legacy_request) == "legacy"


def test_invocation_repositories_prefers_list_and_falls_back_to_legacy() -> None:
    assert daemon_module.invocation_repositories(None) == []
    assert daemon_module.invocation_repositories(RunnerInvocation()) == []
    legacy = RunnerInvocation(repository=RunnerRepository(repository_id="legacy"))
    got = daemon_module.invocation_repositories(legacy)
    assert len(got) == 1
    assert got[0].repository_id == "legacy"
    multi = RunnerInvocation(
        repository=RunnerRepository(repository_id="legacy"),
        repositories=[RunnerRepository(repository_id="a"), RunnerRepository(repository_id="b")],
    )
    got = daemon_module.invocation_repositories(multi)
    assert [repo.repository_id for repo in got] == ["a", "b"]


async def test_checkout_invocation_repositories_skips_legacy_without_clone_url(tmp_path: Path) -> None:
    inv = RunnerInvocation(repository=RunnerRepository(repository_id="legacy", clone_url="  "))
    await daemon_module.checkout_invocation_repositories(None, str(tmp_path), inv)


# --- Workspace edit gate ---


async def test_workspace_write_fence_excludes_tasks_and_stale_writes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    workspace = root / "runs" / "fenced"
    workspace.mkdir(parents=True)
    (workspace / "note.txt").write_text("before", encoding="utf-8")
    daemon = _bare_daemon(str(root))
    request = RunnerWorkspaceRequest(
        run_id="fenced",
        run_status="waiting",
        operation=RunnerWorkspaceOperationWrite,
        path="note.txt",
        content="after",
        expected_sha256=workspace_content_sha("before"),
    )
    gate = daemon.workspace_gate(request.run_id)
    gate.rlock()
    try:
        blocked = await daemon.read_runner_workspace(None, request)
    finally:
        gate.unlock()
    assert blocked.status == 409
    result = await daemon.read_runner_workspace(None, request)
    assert result.status == 200
    stale = await daemon.read_runner_workspace(None, request)
    assert stale.status == 409

    # A late remote file operation keeps the runner-local fence even after the
    # API has stopped waiting. A new task cannot enter until it actually ends.
    gate.lock()
    entered = threading.Event()
    done = threading.Event()

    def wait_for_task() -> None:
        gate.rlock()
        entered.set()
        gate.unlock()
        done.set()

    worker = threading.Thread(target=wait_for_task)
    worker.start()
    try:
        assert not entered.wait(0.04), "task overlapped pending file operation"
    finally:
        gate.unlock()
    worker.join(timeout=2.0)
    assert done.is_set()


async def test_main_bot_conversation_workspace_writer_keeps_hash_checks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    workspace = root / "runs" / "group-write"
    workspace.mkdir(parents=True)
    (workspace / "note.txt").write_text("before", encoding="utf-8")
    daemon = _bare_daemon(str(root))
    request = RunnerWorkspaceRequest(
        run_id="group-write",
        run_status="running",
        operation=RunnerWorkspaceOperationWrite,
        path="note.txt",
        content="after",
        expected_sha256=workspace_content_sha("before"),
    )
    gate = daemon.workspace_gate(request.run_id)
    gate.rlock()
    try:
        result = await daemon.read_runner_workspace(None, request)
        assert result.status == 409, "ordinary writer bypassed active LOOP"
        request.run_kind = RunKindWorkspace
        result = await daemon.read_runner_workspace(None, request)
        assert result.status == 200, "group write blocked"
        stale = await daemon.read_runner_workspace(None, request)
        assert stale.status == 409, "stale group write overwrote file"
    finally:
        gate.unlock()


# --- Sandbox runs ---


def test_queued_task_with_legacy_requirements_keeps_codex_login_relay() -> None:
    queued = {
        "id": "rt-queued",
        "runId": "run-queued",
        "workspace": "runs/run-queued/workspace",
        "provider": "codex",
        "invocation": {"credentialSource": "local"},
        "sandbox": {"profile": {"driver": "docker"}, "requirements": {"privateHome": True}},
    }
    cases = [
        ("Docker Codex account login", "codex", "docker", "local", True),
        ("Docker Codex API key", "codex", "docker", "personal", False),
        ("native Codex account login", "codex", "native", "local", False),
        ("Docker Claude account login", "claude-code", "docker", "local", False),
    ]
    for _name, provider, driver, auth_mode, want_relay in cases:
        task = RunnerTask.from_wire(json.loads(json.dumps(queued)))
        task.provider = provider
        task.sandbox.profile.driver = driver
        task.invocation.credential_source = auth_mode

        requirements, resources = run_sandbox.task_sandbox_spec(task)
        assert requirements.private_home is True
        assert requirements.runner_login_relay is want_relay
        assert task.sandbox.requirements.runner_login_relay is False
        if want_relay:
            _, with_relay, _ = run_sandbox.run_sandbox_key(task, requirements, resources)
            requirements.runner_login_relay = False
            _, without_relay, _ = run_sandbox.run_sandbox_key(task, requirements, resources)
            assert with_relay != without_relay


async def test_shared_run_tasks_reuse_one_sandbox_until_cleanup(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))

    def make_task(task_id: str, run_id: str, workspace: str, provider: str) -> RunnerTask:
        return RunnerTask(
            id=task_id,
            run_id=run_id,
            workspace=workspace,
            provider=provider,
            sandbox=RunnerSandboxSpec(profile=SandboxProfile(id="p", driver="local")),
        )

    async def acquire(task: RunnerTask) -> Any:
        sandbox, release, err = await daemon.acquire_task_sandbox(None, task)
        assert err is None
        if callable(release):
            release()
        return sandbox

    first = await acquire(make_task("t1", "run-1", "runs/run-1/workspace", "terminal"))
    assert await acquire(make_task("t2", "run-1", "runs/run-1/workspace", "terminal")) is first
    other = await acquire(make_task("t3", "run-1", "runs/run-1/workspace", "codex"))
    assert other is not first
    legacy = await acquire(make_task("t4", "run-1", "runs/run-1/node", "terminal"))
    assert legacy is not first
    assert len(daemon.run_sandboxes) == 2
    await daemon.close_run_sandboxes(None, "run-1")
    assert len(daemon.run_sandboxes) == 0
    again = await acquire(make_task("t5", "run-1", "runs/run-1/workspace", "terminal"))
    assert again is not first


async def test_child_run_sandbox_in_parent_checkout(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    spec = RunnerSandboxSpec(profile=SandboxProfile(id="p", driver="local"))
    parent, release_parent, err = await daemon.acquire_task_sandbox(
        None,
        RunnerTask(id="t1", run_id="run-parent", workspace="runs/run-parent/workspace", provider="terminal", sandbox=spec),
    )
    assert err is None
    release_parent()
    child, release_child, err = await daemon.acquire_task_sandbox(
        None,
        RunnerTask(
            id="t2", run_id="run-child", workspace="runs/run-parent/workspace", provider="terminal", sandbox=spec
        ),
    )
    assert err is None
    release_child()
    assert child is not parent
    assert len(daemon.run_sandboxes) == 2
    await daemon.close_run_sandboxes(None, "run-child")
    assert len(daemon.run_sandboxes) == 1
    assert not run_sandbox.shared_run_workspace("runs/../workspace")
    assert not run_sandbox.shared_run_workspace("runs/a/b/workspace")


async def test_idle_shared_run_sandbox_is_reaped(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    spec = RunnerSandboxSpec(profile=SandboxProfile(id="p", driver="local"))
    _, release_idle, err = await daemon.acquire_task_sandbox(
        None,
        RunnerTask(id="t1", run_id="run-idle", workspace="runs/run-idle/workspace", provider="terminal", sandbox=spec),
    )
    assert err is None
    release_idle()
    _, release_busy, err = await daemon.acquire_task_sandbox(
        None,
        RunnerTask(id="t2", run_id="run-busy", workspace="runs/run-busy/workspace", provider="terminal", sandbox=spec),
    )
    assert err is None
    try:
        await asyncio.sleep(0.005)
        await daemon.reap_idle_run_sandboxes(None, 0.001)
        assert len(daemon.run_sandboxes) == 1
        assert next(iter(daemon.run_sandboxes.values())).run_id == "run-busy"
        await daemon.close_all_run_sandboxes(None)
        assert len(daemon.run_sandboxes) == 0
    finally:
        release_busy()


# --- Task lease ---


class _LeaseClient:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls = 0
        self.complete_calls: list[Any] = []
        self.tasks_by_id: dict[str, Any] = {}

    async def renew_lease(self, _ctx: Any, task_id: str) -> Any:
        self.calls += 1
        result = self._handler(self.calls)
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result

    async def complete(self, _ctx: Any, task_id: str, req: Any) -> None:
        self.complete_calls.append((task_id, req))


async def test_task_lease_loop_renews_during_preparation_and_cancels_on_rejection() -> None:
    for kind in ("cancel", "lost", "unauthorized", "transient"):

        def handle(call: int, kind: str = kind) -> Any:
            if call == 1 and kind == "transient":
                return RuntimeError("service unavailable")
            if call < 3:
                return RenewResponse(lease_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1))
            if kind == "lost":
                return TaskLeaseLost()
            if kind == "unauthorized":
                return Unauthorized()
            return RenewResponse(desired_state=RunnerTaskDesiredCancel)

        daemon = Daemon(Config(), client=_LeaseClient(handle))
        until = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        ctx, stop = task_lease.keep_task_lease(
            daemon, None, RunnerTask(id="slow-preparation", lease_until=until), 0.01
        )
        try:
            assert task_lease.task_lease_managed(ctx), "processes would start a duplicate renewal loop"
            await asyncio.wait_for(ctx.wait(), timeout=2.0)
            assert daemon.client.calls >= 3
        finally:
            stop()
            await stop.wait()


async def test_task_lease_stops_at_last_acknowledged_expiry() -> None:
    never = asyncio.Event()

    async def hang() -> Any:
        await never.wait()

    client = _LeaseClient(lambda _call: hang())
    daemon = Daemon(Config(), client=client)
    until = dt.datetime.now(dt.UTC) + dt.timedelta(milliseconds=40)
    ctx, stop = task_lease.keep_task_lease(
        daemon, None, RunnerTask(id="lost-network", lease_until=until), 1.0
    )
    try:
        await asyncio.wait_for(ctx.wait(), timeout=1.0)
    finally:
        stop()
        await stop.wait()


async def test_task_releases_workspace_gate_before_reporting_completion(tmp_path: Path) -> None:
    held_at_complete: list[int] = []
    daemon_holder: list[Daemon] = []

    class _CompleteClient(_LeaseClient):
        async def complete(self, ctx: Any, task_id: str, req: Any) -> None:
            daemon = daemon_holder[0]
            gate = daemon.workspace_gate("released")
            if gate.try_lock():
                gate.unlock()
                held_at_complete.append(0)
            else:
                held_at_complete.append(1)
            await super().complete(ctx, task_id, req)

    client = _CompleteClient(lambda _call: RenewResponse(lease_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)))
    daemon = Daemon(Config(default_workspace_root=str(tmp_path)), client=client)
    daemon_holder.append(daemon)
    await daemon.execute_task(
        None, RunnerTask(id="released-task", run_id="released", action="unsupported-test-action")
    )
    assert held_at_complete == [0]


def test_claimed_task_renews_while_waiting_for_workspace(tmp_path: Path) -> None:
    renewed = threading.Event()
    completed = threading.Event()

    class _Client:
        def __init__(self) -> None:
            self._loop: asyncio.AbstractEventLoop | None = None

        async def renew_lease(self, _ctx: Any, _task_id: str) -> RenewResponse:
            renewed.set()
            return RenewResponse(lease_until=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1))

        async def complete(self, _ctx: Any, _task_id: str, _req: Any) -> None:
            completed.set()

    daemon = Daemon(Config(default_workspace_root=str(tmp_path / "root")), client=_Client())
    gate = daemon.workspace_gate("preparing")
    gate.lock()
    errors: list[BaseException] = []

    def rundaemon() -> None:
        try:
            asyncio.run(
                daemon.execute_task(
                    None, RunnerTask(id="preparing-task", run_id="preparing", action="unsupported-test-action")
                )
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=rundaemon)
    worker.start()
    try:
        assert renewed.wait(2.0), "claimed task did not renew before acquiring its workspace"
    finally:
        gate.unlock()
    worker.join(timeout=3.0)
    assert not worker.is_alive(), "task did not release its lease loop"
    assert not errors, errors
    assert completed.is_set(), "task did not report completion"


# --- Workspace and checkpoints ---


async def test_runner_workspace_rejects_unsafe_run_id(tmp_path: Path) -> None:
    daemon = _bare_daemon(str(tmp_path))
    response = await daemon.read_runner_workspace(
        None,
        RunnerWorkspaceRequest(
            run_id="../escape",
            operation="info",
            workspace_layout=RunnerWorkspaceLayoutShared,
        ),
    )
    assert response.error != ""


async def test_runner_refills_archived_files_without_overwriting_edits(tmp_path: Path) -> None:
    root = tmp_path / "root"
    workspace = root / "runs" / "legacy-reports" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "change-report.md").write_text("new edits", encoding="utf-8")
    daemon = _bare_daemon(str(root))
    files = [
        WorkspaceArtifactFile(path="design.md", content="design", sha256=workspace_content_sha("design")),
        WorkspaceArtifactFile(path="change-report.md", content="old", sha256=workspace_content_sha("old")),
    ]
    request = RunnerWorkspaceRequest(
        run_id="legacy-reports",
        run_status="waiting",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationArtifacts,
        artifact_files=files,
    )
    gate = daemon.workspace_gate(request.run_id)
    gate.rlock()
    try:
        result = await daemon.read_runner_workspace(None, request)
    finally:
        gate.unlock()
    assert result.status == 409, "active execution not fenced"
    request.run_status = "running"
    result = await daemon.read_runner_workspace(None, request)
    assert result.status == 409, "active LOOP accepted"
    request.run_status = "waiting"
    result = await daemon.read_runner_workspace(None, request)
    payload = result.payload if isinstance(result.payload, dict) else json.loads(str(result.payload))
    assert result.error == ""
    assert payload.get("restoredArtifacts") == ["design.md"]
    assert (workspace / "change-report.md").read_text(encoding="utf-8") == "new edits"

    # Task execution receives the same refill even if no Main Bot/IDE operation preceded it.
    (workspace / "design.md").unlink()
    inv = RunnerInvocation(
        archived_files=files,
        inputs=[RunnerInputFile(path=".agentflow/inputs/design/design.md", content="readonly input")],
    )
    prepare_invocation_workspace(str(workspace), inv)
    assert (workspace / "design.md").read_text(encoding="utf-8") == "design"
    assert (workspace / "change-report.md").read_text(encoding="utf-8") == "new edits"


async def test_runner_checkpoint_transfer_uses_execution_fence(tmp_path: Path) -> None:
    root = tmp_path / "root"
    workspace = root / "runs" / "checkpoint" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "note").write_text("saved", encoding="utf-8")
    daemon = _bare_daemon(str(root))
    try:
        request = RunnerWorkspaceRequest(
            run_id="checkpoint",
            run_status="succeeded",
            workspace_layout=RunnerWorkspaceLayoutShared,
            operation=RunnerWorkspaceOperationCheckpointExport,
        )
        gate = daemon.workspace_gate(request.run_id)
        gate.lock()
        try:
            response = await daemon.read_runner_workspace(None, request)
        finally:
            gate.unlock()
        assert response.status == 409, "export raced active execution"
        response = await daemon.read_runner_workspace(None, request)
        assert response.error == "", response.error
        payload = response.payload if isinstance(response.payload, dict) else json.loads(bytes(response.payload).decode("utf-8"))
        transfer = WorkspaceCheckpointTransfer.from_wire(payload)
        assert transfer.id != "", "invalid export"
        request.operation = RunnerWorkspaceOperationCheckpointRead
        request.checkpoint_transfer = WorkspaceCheckpointTransfer(id=transfer.id)
        # An immutable export can be read while new work owns the workspace gate.
        gate.lock()
        try:
            response = await daemon.read_runner_workspace(None, request)
        finally:
            gate.unlock()
        assert response.error == "", response.error
    finally:
        close = getattr(daemon.checkpoint_transfers, "close", None)
        if callable(close):
            close()


async def test_runner_checkpoint_status_distinguishes_busy_missing_and_surviving_workspace(
    tmp_path: Path,
) -> None:
    root_dir = tmp_path / "root"
    daemon = _bare_daemon(str(root_dir))
    request = RunnerWorkspaceRequest(
        run_id="probe",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationCheckpointStatus,
    )
    gate = daemon.workspace_gate(request.run_id)
    gate.rlock()
    try:
        response = await daemon.read_runner_workspace(None, request)
    finally:
        gate.unlock()
    assert response.code == WorkspaceErrorBusy
    response = await daemon.read_runner_workspace(None, request)
    assert response.status == 404
    assert response.code == WorkspaceErrorMissing
    root = daemon.runner_workspace_root(request)
    os.makedirs(root, mode=0o700, exist_ok=True)
    # A cheap presence probe must not archive files or follow workspace links.
    (Path(root) / ".git").write_text("gitdir: /outside\n", encoding="utf-8")
    response = await daemon.read_runner_workspace(None, request)
    assert response.status == 200
    assert response.error == ""


async def test_runner_workspace_checkpoint_restore(tmp_path: Path) -> None:
    root = tmp_path / "root"
    workspace = root / "runs" / "checkpoint" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "note").write_text("latest", encoding="utf-8")
    daemon = _bare_daemon(str(root))
    request = RunnerWorkspaceRequest(
        run_id="checkpoint",
        run_status="succeeded",
        workspace_layout=RunnerWorkspaceLayoutShared,
        operation=RunnerWorkspaceOperationCheckpoint,
    )
    response = await daemon.read_runner_workspace(None, request)
    assert response.error == "", response.error
    payload = response.payload if isinstance(response.payload, dict) else json.loads(bytes(response.payload).decode("utf-8"))
    checkpoint = payload.get("checkpoint")
    if isinstance(checkpoint, str):
        import base64

        checkpoint = base64.b64decode(checkpoint)
    assert checkpoint, "checkpoint payload missing"
    import shutil

    shutil.rmtree(workspace)
    request.operation = RunnerWorkspaceOperationRestore
    request.checkpoint = checkpoint
    restored = await daemon.read_runner_workspace(None, request)
    assert restored.error == "", restored.error
    assert (workspace / "note").read_text(encoding="utf-8") == "latest", "runner changes lost"
    overwritten = await daemon.read_runner_workspace(None, request)
    assert overwritten.error != "", "existing workspace overwritten"
