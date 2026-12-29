"""Workspace preparation receipts, replay protection, and output redaction tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hhcortex.domain.models import (
    RepositoryContext,
    SOPCheckpoint,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from hhcortex.runtime import workspace_preparation as wp
from hhcortex.runtime import workspace_terminal_sandbox as ws_terminal_sandbox
from hhcortex.runtime.core import RunCredentials
from hhcortex.runtime.workspace_checkpoint import (
    create_workspace_checkpoint,
    restore_workspace_checkpoint,
)


class FakePrepSandbox:
    def __init__(
        self,
        workspace: str,
        sandbox_id: str = "prep",
        output: str = "",
        results: list[object] | None = None,
    ) -> None:
        self.workspace = workspace
        self._id = sandbox_id
        self.specs: list[object] = []
        self.output = output
        self.results = list(results or [])
        self.credentials = SimpleNamespace()

    def driver(self) -> str:
        return "local"

    def id(self) -> str:
        return self._id

    async def exec(self, ctx, spec, sink):
        self.specs.append(spec)
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return self.output, None


def _node(
    node_id: str,
    name: str = "",
    script: str = "echo ok",
    *,
    rebuild: bool = True,
    node_type: str = "script",
    execution_scope: str = "",
    command: str = "",
    script_language: str = "",
    credential_env: dict[str, str] | None = None,
) -> WorkflowNode:
    return WorkflowNode(
        id=node_id,
        name=name or node_id,
        type=node_type,
        script=script,
        command=command,
        script_language=script_language,
        execution_scope=execution_scope,
        run_on_workspace_rebuild=rebuild,
        credential_env=dict(credential_env or {}),
    )


def _workflow(
    nodes: list[WorkflowNode],
    edges: list[WorkflowEdge] | None = None,
    **kwargs,
) -> WorkflowDefinition:
    return WorkflowDefinition(nodes=nodes, edges=edges or [], **kwargs)


def _repo(
    workspace_dir: str = "code",
    *,
    name: str = "code",
    repository_id: str = "repo-1",
) -> RepositoryContext:
    return RepositoryContext(
        repository_id=repository_id,
        name=name,
        workspace_dir=workspace_dir,
        clone_url="https://git.example.com/team/code.git",
        base_branch="main",
        work_branch="feature/x",
    )


@pytest.fixture
def fake_epoch(monkeypatch: pytest.MonkeyPatch):
    epoch = {"value": "local:test-epoch"}

    async def identity(workspace, driver, environment):
        return epoch["value"]

    monkeypatch.setattr(ws_terminal_sandbox, "filesystem_environment_identity", identity)
    return epoch


def test_tail_at_rune_boundary_keeps_valid_utf8() -> None:
    assert wp.tail_at_rune_boundary("hello", 10) == "hello"
    assert wp.tail_at_rune_boundary("hello", 3) == "llo"
    assert wp.tail_at_rune_boundary("中文", 4) == "文"
    assert wp.tail_at_rune_boundary("中文", 5) == "文"
    assert wp.tail_at_rune_boundary("中文", 6) == "中文"
    assert wp.tail_at_rune_boundary("中文", 0) == ""
    text = wp.tail_at_rune_boundary("a" * 3 + "中" * 4, 7)
    assert text == "中中"
    assert len(text.encode("utf-8")) == 6


def test_preparation_failure_detail_filters_noise_and_bounds_output() -> None:
    output = "usage: tool\n\n" + "\n".join(f"line {i}" for i in range(10))
    output += "\nrun [--flag] [--other]"
    assert wp.preparation_failure_detail(output) == "\n".join(f"line {i}" for i in range(2, 10))

    huge = "\n".join(["x" * 600 for _ in range(8)])
    detail = wp.preparation_failure_detail(huge)
    assert detail.startswith("…\n")
    assert len(detail.encode("utf-8")) <= 2048
    assert detail.endswith("x")
    assert wp.preparation_failure_detail("   \n\n") == ""


def test_redact_preparation_output_masks_all_secret_sources() -> None:
    sb = SimpleNamespace(
        credentials=SimpleNamespace(
            code_buddy=SimpleNamespace(api_key="buddy-secret"),
            codex=None,
            claude_code=None,
            git_http_credentials={"github.com": SimpleNamespace(token="git-secret")},
            extra={"TOKEN": "extra-secret"},
            mcp_servers=[
                SimpleNamespace(
                    headers={"Authorization": "Bearer bearer-secret"},
                    environment={"API_TOKEN": "mcp-secret"},
                )
            ],
        )
    )
    output = (
        "buddy-secret git-secret extra-secret bearer-secret mcp-secret "
        "\x1b[31mred\x1b[0m API_KEY=abc https://user:pass@host/x"
    )
    redacted = wp.redact_preparation_output(sb, output)
    for secret in ("buddy-secret", "git-secret", "extra-secret", "bearer-secret", "mcp-secret"):
        assert secret not in redacted
    assert "\x1b" not in redacted
    assert "red" in redacted
    assert "API_KEY=[redacted]" in redacted
    assert "https://[redacted]@host/x" in redacted


def test_preparation_scope_elements_and_shared_root_scope_receipts(tmp_path: Path) -> None:
    assert wp.preparation_scope_elements() == ["workspace-preparation"]
    assert wp.preparation_scope_elements("") == ["workspace-preparation"]
    hashed = wp.preparation_scope_elements("run-1")
    assert hashed == ["workspace-preparation", hashlib.sha256(b"run-1").hexdigest()]
    assert wp.preparation_scope_elements("run-2") != hashed

    import asyncio

    root = str(tmp_path)
    asyncio.run(
        wp.save_workspace_preparation_status(
            root, wp.WorkspacePreparationStatus(status="ready", step_name="parent"), "parent"
        )
    )
    asyncio.run(
        wp.save_workspace_preparation_status(
            root, wp.WorkspacePreparationStatus(status="failed", error="child"), "child"
        )
    )
    assert wp.read_workspace_preparation_status(root, "parent").status == "ready"
    assert wp.read_workspace_preparation_status(root, "child").status == "failed"
    assert wp.read_workspace_preparation_status(root).status == "unprepared"
    assert (tmp_path / ".agentflow" / "workspace-preparation" / hashlib.sha256(b"parent").hexdigest() / "state.json").exists()


def test_public_status_clears_volatile_fields_without_mutating() -> None:
    state = wp.WorkspacePreparationStatus(
        status="ready",
        step_name="setup",
        steps=[
            wp.WorkspacePreparationStep(
                node_id="n1",
                name="Setup",
                status="ready",
                error="",
                output="sensitive output",
                finished_at="2026-01-01T00:00:00Z",
                fingerprint="abc",
            )
        ],
        updated_at="2026-01-01T00:00:00Z",
        environment="local:epoch",
        replay_blocked=True,
    )
    public = wp.public_workspace_preparation_status(state)
    assert public.environment == ""
    assert public.replay_blocked is False
    assert public.steps[0].output == ""
    assert public.steps[0].fingerprint == ""
    assert public.steps[0].node_id == "n1"
    assert state.environment == "local:epoch"
    assert state.replay_blocked is True
    assert state.steps[0].output == "sensitive output"
    assert state.steps[0].fingerprint == "abc"


def test_workspace_preparation_workflow_group_snapshot_and_fingerprint() -> None:
    top = _workflow([_node("top", "Top", "echo top")])
    snapshot_node = _node("snap", "Snap", "echo snap")
    snapshot = _workflow([snapshot_node], sandbox_snapshot=None)
    sentinel = object()
    group = _workflow(
        [top.nodes[0]],
        collaboration_mode="group",
        sop_checkpoint=SOPCheckpoint(workflow=snapshot, nodes=[]),
        sandbox_snapshot=sentinel,
    )
    resolved = wp.workspace_preparation_workflow(group)
    assert resolved is not snapshot
    assert [node.id for node in resolved.nodes] == ["snap"]
    assert resolved.nodes[0].script == "echo snap"
    assert resolved.sandbox_snapshot is sentinel
    assert group.sop_checkpoint.workflow.sandbox_snapshot is None
    plain = _workflow([top.nodes[0]], collaboration_mode="single")
    assert wp.workspace_preparation_workflow(plain) is plain
    repo = _repo()
    first = wp.preparation_fingerprint(snapshot_node, [repo], None)
    assert first == wp.preparation_fingerprint(_node("snap", "Snap", "echo snap"), [repo], None)
    assert first != wp.preparation_fingerprint(_node("snap", "Snap", "echo changed"), [repo], None)


def test_preparation_command_builds_scope_and_repository_exports() -> None:
    repo = _repo(workspace_dir="code dir", name="Repo", repository_id="rid-9")
    script = wp.preparation_command(_node("n1", script="echo hi", execution_scope="repositories"), repo)
    assert script.startswith('export AGENTFLOW_WORKSPACE="$PWD"\n')
    assert "AGENTFLOW_EXECUTION_SCOPE=" in script
    assert "AGENTFLOW_REPOSITORY_ID=" in script
    assert "export AGENTFLOW_REPOSITORY_NAME='Repo'" in script
    assert "export AGENTFLOW_REPOSITORY_DIR='code dir'" in script
    assert "cd -- 'code dir' || exit $?" in script
    assert script.endswith("echo hi")

    python_script = wp.preparation_command(_node("n2", script="print(1)", script_language="python"), None)
    assert "python3 -c " in python_script
    assert python_script.endswith("'print(1)'")

    command_node = _node("n3", node_type="command", command="echo from-command", script="ignored")
    assert wp.preparation_command(command_node, None).endswith("echo from-command")


async def test_record_workspace_preparation_validates_and_truncates(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws), "scope-a")
    wf_plain = _workflow([_node("n1", "Build", rebuild=False)])

    state, err = await wp.record_workspace_preparation(None, sb, wf_plain, [], "n1", "out")
    assert state.status == "unprepared"
    assert err is not None
    assert str(err) == "节点 n1 未启用工作区重建执行"

    wf_agent = _workflow([_node("n1", "Agent", rebuild=True, node_type="agent")])
    state, err = await wp.record_workspace_preparation(None, sb, wf_agent, [], "n1", "out")
    assert state.status == "unprepared"
    assert err is not None
    assert str(err) == "工作区重建节点必须为脚本"

    wf = _workflow([_node("n1", "Build", script="echo build")])
    state, err = await wp.record_workspace_preparation(None, sb, wf, [], "n1", "first")
    assert err is None
    assert state.status == "ready"
    assert len(state.steps) == 1
    assert state.steps[0].output == "first"

    big = "a" * 40000
    state, err = await wp.record_workspace_preparation(None, sb, wf, [], "n1", big)
    assert err is None
    assert len(state.steps) == 1
    assert len(state.steps[0].output.encode("utf-8")) == wp.PREPARATION_OUTPUT_LIMIT
    loaded = wp.read_workspace_preparation_status(str(ws), "scope-a")
    assert loaded.status == "ready"
    assert loaded.steps[0].output == "a" * wp.PREPARATION_OUTPUT_LIMIT

    fake_epoch["value"] = "local:other-epoch"
    state, err = await wp.record_workspace_preparation(None, sb, wf, [], "n1", "after")
    assert err is None
    assert len(state.steps) == 1
    assert state.environment == "local:other-epoch"


async def test_ensure_workspace_preparation_runs_in_edge_order(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    events: list[object] = []
    wf = _workflow(
        [
            _node("n2", "Second", "echo second"),
            _node("n1", "First", "echo first"),
        ],
        [
            WorkflowEdge(source="n1", target="n2"),
        ],
    )
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], events.append)
    assert err is None
    assert state.status == "ready"
    assert [step.node_id for step in state.steps] == ["n1", "n2"]
    assert [event.name for event in events] == [
        "workspace.preparation.started",
        "workspace.preparation.completed",
        "workspace.preparation.started",
        "workspace.preparation.completed",
    ]
    assert events[0].attributes == {"preparationNodeId": "n1", "preparationNodeName": "First"}
    scripts = [spec.argv[-1] for spec in sb.specs]
    assert "echo first" in scripts[0]
    assert "echo second" in scripts[1]
    receipt = ws / ".agentflow" / "workspace-preparation" / hashlib.sha256(b"prep").hexdigest() / "state.json"
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data["status"] == "ready"
    assert data["environment"] == "local:test-epoch"


async def test_ensure_workspace_preparation_flag_off_runs_nothing(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    wf = _workflow([_node("n1", "Noop", "echo skipped", rebuild=False)])
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert err is None
    assert state.status == "ready"
    assert state.steps == []
    assert sb.specs == []


async def test_ensure_workspace_preparation_failure_includes_bounded_detail(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws), output="usage: bad\nfirst detail\nsecond detail")
    sb.results = [("usage: bad\nfirst detail\nsecond detail", RuntimeError("boom"))]
    events: list[object] = []
    wf = _workflow([_node("n1", "Setup", "echo fail")])
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], events.append)
    assert err is not None
    assert state.status == "failed"
    assert state.error == str(err)
    assert state.steps[0].status == "failed"
    assert str(err).startswith("恢复工作区 Setup：boom\n")
    assert "first detail" in str(err)
    assert "second detail" in str(err)
    assert "usage:" not in str(err)
    assert [event.name for event in events] == [
        "workspace.preparation.started",
        "workspace.preparation.failed",
    ]
    assert events[-1].attributes == {"preparationNodeId": "n1", "preparationNodeName": "Setup"}
    loaded = wp.read_workspace_preparation_status(str(ws), "prep")
    assert loaded.status == "failed"
    assert loaded.environment == "local:test-epoch"


async def test_ensure_workspace_preparation_replay_block(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    await wp.save_workspace_preparation_status(
        str(ws),
        wp.WorkspacePreparationStatus(status="ready", environment="local:test-epoch", steps=[]),
        "prep",
    )
    wf = _workflow([_node("n1", "Setup", "echo must-not-run")])
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert err is not None
    assert "执行记录" in str(err)
    assert "避免重复操作" in str(err)
    assert state.replay_blocked is True
    assert state.status == "failed"
    assert sb.specs == []
    loaded = wp.read_workspace_preparation_status(str(ws), "prep")
    assert loaded.replay_blocked is True


async def test_ensure_workspace_preparation_group_snapshot_and_validation(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    snapshot = _workflow([_node("snap", "Snap", "echo snapshot-script")])
    wf = _workflow(
        [_node("top", "Top", "echo top-script", rebuild=False)],
        collaboration_mode="group",
        sop_checkpoint=SOPCheckpoint(workflow=snapshot, nodes=[]),
    )
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert err is None
    assert state.status == "ready"
    assert len(sb.specs) == 1
    assert "echo snapshot-script" in sb.specs[0].argv[-1]

    invalid = _workflow([_node("bad", "Bad", "echo", node_type="agent")])
    state, err = await wp.ensure_workspace_preparation(None, sb, invalid, [], None)
    assert err is not None
    assert state.status == "failed"
    assert "only script nodes may run on workspace rebuild" in str(err)

    cycle = _workflow(
        [_node("a", "A"), _node("b", "B")],
        [WorkflowEdge(source="a", target="b"), WorkflowEdge(source="b", target="a")],
    )
    state, err = await wp.ensure_workspace_preparation(None, sb, cycle, [], None)
    assert err is not None
    assert "循环依赖" in str(err)
    missing = _workflow([_node("a", "A")], [WorkflowEdge(source="ghost", target="a")])
    state, err = await wp.ensure_workspace_preparation(None, sb, missing, [], None)
    assert err is not None
    assert "ghost" in str(err)


async def test_ensure_workspace_preparation_repository_scope_and_credentials(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    repo_a = _repo("code-a", name="A", repository_id="id-a")
    repo_b = _repo("code-b", name="B", repository_id="id-b")
    sb = FakePrepSandbox(str(ws))
    wf = _workflow([_node("n1", "Repos", "echo repo", execution_scope="repositories")])
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [repo_a, repo_b], None)
    assert err is None
    assert state.status == "ready"
    assert len(sb.specs) == 2
    assert "AGENTFLOW_REPOSITORY_NAME='A'" in sb.specs[0].argv[-1]
    assert "AGENTFLOW_REPOSITORY_NAME='B'" in sb.specs[1].argv[-1]

    empty_repo_wf = _workflow([_node("n1", "Repos", "echo repo", execution_scope="repositories")])
    state, err = await wp.ensure_workspace_preparation(None, sb, empty_repo_wf, [], None)
    assert err is not None
    assert "需要代码仓库" in str(err)

    cred_sb = FakePrepSandbox(str(ws), "cred")
    cred_sb.credential_snapshot = lambda: RunCredentials(extra={"Extra": "sekret"})
    cred_wf = _workflow([_node("n1", "Cred", "echo cred", credential_env={"API_TOKEN": "Extra"})])
    state, err = await wp.ensure_workspace_preparation(None, cred_sb, cred_wf, [], None)
    assert err is None
    assert state.status == "ready"
    spec = cred_sb.specs[0]
    assert "extra" in spec.credential_bindings
    assert spec.extra_credential_env == {"API_TOKEN": "Extra"}

    missing_sb = FakePrepSandbox(str(ws), "missing")
    missing_sb.credential_snapshot = lambda: RunCredentials(extra={})
    state, err = await wp.ensure_workspace_preparation(None, missing_sb, cred_wf, [], None)
    assert err is not None
    assert "需求责任人未配置凭证 Extra，请先在个人配置中保存" in str(err)


async def test_ensure_workspace_preparation_reuses_ready_step_fingerprint(tmp_path: Path, fake_epoch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    wf = _workflow([_node("n1", "Setup", "echo once")])
    first_state, first_err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert first_err is None
    assert first_state.status == "ready"
    assert len(sb.specs) == 1
    second_state, second_err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert second_err is None
    assert second_state.status == "ready"
    assert len(sb.specs) == 1
    assert second_state.steps[0].fingerprint == first_state.steps[0].fingerprint


# --- Workspace preparation gaps ---


def test_tail_at_rune_boundary_keeps_short_input_and_ascii_tail() -> None:
    for text in ("", "abc", "错误"):
        assert wp.tail_at_rune_boundary(text, len(text.encode("utf-8"))) == text
    assert wp.tail_at_rune_boundary("0123456789", 4) == "6789"
    assert wp.tail_at_rune_boundary("a错误", 4) == "误"
    long = "错误" * 1000
    for limit in (1, 2, 3, 4, 5, 100, 1001):
        tail = wp.tail_at_rune_boundary(long, limit)
        assert len(tail.encode("utf-8")) <= limit
        assert long.endswith(tail)
        if limit >= 4:
            assert len(tail.encode("utf-8")) > limit - 4


def test_preparation_failure_detail_tail_stays_within_limit() -> None:
    detail = wp.preparation_failure_detail("错" * 3000)
    assert detail.startswith("…\n")
    assert len(detail.encode("utf-8")) <= 2 << 10
    assert "错" in detail


async def test_record_workspace_preparation_preserves_exact_limit_and_truncates_long_output(
    tmp_path: Path, fake_epoch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws), "record-limit")
    wf = _workflow([_node("setup", "setup", "true")])
    exact = "a" * wp.PREPARATION_OUTPUT_LIMIT
    _, err = await wp.record_workspace_preparation(None, sb, wf, [], "setup", exact)
    assert err is None
    state = wp.read_workspace_preparation_status(str(ws), sb.id())
    assert len(state.steps) == 1
    assert state.steps[0].output == exact

    long = "head-" + "b" * wp.PREPARATION_OUTPUT_LIMIT + "-tail"
    _, err = await wp.record_workspace_preparation(None, sb, wf, [], "setup", long)
    assert err is None
    state = wp.read_workspace_preparation_status(str(ws), sb.id())
    assert len(state.steps) == 1
    assert state.steps[0].output == long[: wp.PREPARATION_OUTPUT_LIMIT]


async def test_preparation_retains_other_successful_receipts_when_plan_is_temporarily_smaller(
    tmp_path: Path, fake_epoch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    wf = _workflow(
        [
            _node("index", "index", "echo index"),
            _node("env", "env", "echo env"),
        ],
        [WorkflowEdge(source="env", target="index")],
    )
    for node in wp.preparation_nodes(wf):
        _, err = await wp.record_workspace_preparation(
            None, sb, wf, [], node.id, f"{node.id}-ready"
        )
        assert err is None

    partial = _workflow(
        [
            _node("index", "index", "echo index", rebuild=False),
            _node("env", "env", "echo env"),
        ],
        [WorkflowEdge(source="env", target="index")],
    )
    state, err = await wp.ensure_workspace_preparation(None, sb, partial, [], None)
    assert err is None
    assert state.status == "ready"
    assert sb.specs == []
    assert [step.node_id for step in wp.read_workspace_preparation_status(str(ws), sb.id()).steps] == [
        "env",
        "index",
    ]

    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert err is None
    assert state.status == "ready"
    assert sb.specs == []
    loaded = wp.read_workspace_preparation_status(str(ws), sb.id())
    assert [step.output for step in loaded.steps] == ["env-ready", "index-ready"]


async def test_preparation_missing_same_environment_receipt_blocks_without_replaying(
    tmp_path: Path, fake_epoch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sb = FakePrepSandbox(str(ws))
    wf = _workflow(
        [
            _node("index", "index", "echo index"),
            _node("env", "env", "echo env"),
        ],
        [WorkflowEdge(source="env", target="index")],
    )
    empty = _workflow(
        [
            _node("index", "index", "echo index", rebuild=False),
            _node("env", "env", "echo env", rebuild=False),
        ],
        [WorkflowEdge(source="env", target="index")],
    )
    state, err = await wp.ensure_workspace_preparation(None, sb, empty, [], None)
    assert err is None
    assert state.status == "ready"
    assert sb.specs == []
    for _ in range(2):
        state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
        assert err is not None
        assert state.replay_blocked is True
        assert "执行记录" in str(err)
        assert sb.specs == []
    assert not (ws / "source.txt").exists()


async def test_preparation_shared_workspace_scopes_stay_independent(
    tmp_path: Path, fake_epoch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    parent = FakePrepSandbox(str(ws), "parent", output="parent-ready")
    child = FakePrepSandbox(str(ws), "child", output="child-ready")
    parent_wf = _workflow([_node("setup", "Parent setup", "echo parent")])
    child_wf = _workflow([_node("setup", "Child setup", "echo child")])

    state, err = await wp.ensure_workspace_preparation(None, parent, parent_wf, [], None)
    assert err is None
    assert state.status == "ready"
    child_state = wp.read_workspace_preparation_status(str(ws), child.id())
    assert child_state.status == "unprepared"
    assert child_state.steps == []

    state, err = await wp.ensure_workspace_preparation(None, child, child_wf, [], None)
    assert err is None
    assert state.status == "ready"
    state, err = await wp.ensure_workspace_preparation(None, parent, parent_wf, [], None)
    assert err is None
    state, err = await wp.ensure_workspace_preparation(None, child, child_wf, [], None)
    assert err is None

    assert len(parent.specs) == 1
    assert len(child.specs) == 1
    for name in ("parent", "child"):
        state = wp.read_workspace_preparation_status(str(ws), name)
        assert state.status == "ready"
        assert len(state.steps) == 1
        assert f"{name}-ready" in state.steps[0].output


async def test_preparation_record_does_not_overwrite_or_grant_sibling_scope(
    tmp_path: Path, fake_epoch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    parent = FakePrepSandbox(str(ws), "parent")
    child = FakePrepSandbox(str(ws), "child")
    wf = _workflow([_node("setup", "Shared setup definition", "printf x >> count")])

    state, err = await wp.record_workspace_preparation(
        None, parent, wf, [], "setup", "parent normal execution"
    )
    assert err is None
    assert state.status == "ready"
    assert wp.read_workspace_preparation_status(str(ws), child.id()).status == "unprepared"

    state, err = await wp.ensure_workspace_preparation(None, child, wf, [], None)
    assert err is None
    assert len(child.specs) == 1
    state, err = await wp.record_workspace_preparation(
        None, child, wf, [], "setup", "child normal execution"
    )
    assert err is None

    parent_state = wp.read_workspace_preparation_status(str(ws), parent.id())
    assert len(parent_state.steps) == 1
    assert parent_state.steps[0].output == "parent normal execution"
    child_state = wp.read_workspace_preparation_status(str(ws), child.id())
    assert len(child_state.steps) == 1
    assert child_state.steps[0].output == "child normal execution"

    state, err = await wp.ensure_workspace_preparation(None, parent, wf, [], None)
    assert err is None
    assert state.status == "ready"
    assert parent.specs == []


async def test_preparation_scoped_read_never_falls_back_to_legacy_or_unsafe_scope_path(
    tmp_path: Path,
) -> None:
    legacy = wp.WorkspacePreparationStatus(
        status="ready", steps=[wp.WorkspacePreparationStep(node_id="owner")]
    )
    await wp.save_workspace_preparation_status(str(tmp_path), legacy)
    assert wp.read_workspace_preparation_status(str(tmp_path)).status == "ready"

    scope = "../../sibling/unsafe:child"
    assert wp.read_workspace_preparation_status(str(tmp_path), scope).status == "unprepared"
    scoped = wp.WorkspacePreparationStatus(status="failed", error="scoped only")
    await wp.save_workspace_preparation_status(str(tmp_path), scoped, scope)
    loaded = wp.read_workspace_preparation_status(str(tmp_path), scope)
    assert loaded.status == "failed"
    assert loaded.error == "scoped only"
    assert wp.read_workspace_preparation_status(str(tmp_path)).status == "ready"

    base = tmp_path / ".agentflow" / "workspace-preparation"
    entries = list(base.iterdir())
    assert entries
    for entry in entries:
        if entry.is_dir():
            assert len(entry.name) == 64


async def test_preparation_replay_binds_declared_credential_env(
    tmp_path: Path, fake_epoch, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CredentialPrepSandbox(FakePrepSandbox):
        def __init__(self, workspace: str, sandbox_id: str, credentials: RunCredentials) -> None:
            super().__init__(workspace, sandbox_id)
            self._credentials = credentials
            self.credential_snapshot = lambda: self._credentials

        async def exec(self, ctx, spec, sink):
            self.specs.append(spec)
            bindings = list(getattr(spec, "credential_bindings", None) or [])
            extra = self._credentials.extra or {}
            env: dict[str, str] = {}
            if "extra" in bindings:
                for name, kind in (getattr(spec, "extra_credential_env", None) or {}).items():
                    env[name] = extra.get(kind, "")
            token_path = Path(self.workspace) / ".agentflow" / "prep" / "token"
            token_path.parent.mkdir(parents=True, exist_ok=True)
            token_path.write_bytes(env.get("MY_TOOL_TOKEN", "").encode("utf-8"))
            return "ready", None

    def credential_workflow(script: str) -> WorkflowDefinition:
        return _workflow(
            [
                _node(
                    "env",
                    "带凭证的环境脚本",
                    script,
                    credential_env={"MY_TOOL_TOKEN": "gateway"},
                )
            ]
        )

    script = (
        "mkdir -p .agentflow/prep; "
        "printf '%s' \"$MY_TOOL_TOKEN\" > .agentflow/prep/token"
    )
    wf = credential_workflow(script)

    first_root = tmp_path / "first"
    first_root.mkdir()
    sb = CredentialPrepSandbox(
        str(first_root), "prep-cred", RunCredentials(extra={"gateway": "user-first"})
    )
    state, err = await wp.ensure_workspace_preparation(None, sb, wf, [], None)
    assert err is None
    assert state.status == "ready"
    assert (first_root / ".agentflow" / "prep" / "token").read_bytes() == b"user-first"
    assert "extra" in (sb.specs[0].credential_bindings or [])
    assert sb.specs[0].extra_credential_env == {"MY_TOOL_TOKEN": "gateway"}

    archive = await create_workspace_checkpoint(str(first_root))
    restored_root = tmp_path / "restored"
    await restore_workspace_checkpoint(str(restored_root), archive)
    monkeypatch.setenv("MY_TOOL_TOKEN", "host-owned-value")
    assert not (restored_root / ".agentflow" / "prep" / "token").exists()

    restored = CredentialPrepSandbox(
        str(restored_root), "restored", RunCredentials(extra={"gateway": "user-second"})
    )
    state, err = await wp.ensure_workspace_preparation(None, restored, wf, [], None)
    assert err is None
    assert state.status == "ready"
    assert (restored_root / ".agentflow" / "prep" / "token").read_bytes() == b"user-second"

    missing_root = tmp_path / "missing"
    missing_root.mkdir()
    missing = CredentialPrepSandbox(str(missing_root), "missing", RunCredentials())
    state, err = await wp.ensure_workspace_preparation(None, missing, wf, [], None)
    assert err is not None
    assert "gateway" in str(err)
    assert missing.specs == []
