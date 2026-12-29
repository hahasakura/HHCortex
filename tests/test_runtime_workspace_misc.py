"""Managed files, materialization, locks, removal, preview services, credentials, and cache tests."""

from __future__ import annotations

import concurrent.futures
import json
import os
import stat
import threading
from pathlib import Path

import pytest

from hhcortex import gitwork
from hhcortex.domain.assets import MCPServerDefinition
from hhcortex.domain.evolution import RuleDefinition
from hhcortex.domain.models import (
    WorkspacePreviewServiceRequest,
    WorkspacePreviewServiceState,
)
from hhcortex.domain.user import DomainError
from hhcortex.runtime import project_credentials as pc
from hhcortex.runtime import repository_cache as rc
from hhcortex.runtime import run_credentials_extra as extra
from hhcortex.runtime import workspace_preview_service as preview
from hhcortex.runtime.core import (
    BIND_GIT,
    CODEX_CORE_SHELL_ENVIRONMENT,
    CommandSpec,
    RunCredentials,
    with_codex_shell_credentials,
)
from hhcortex.runtime.git_isolation import (
    AGENT_FLOW_GIT_EXCLUDE_BLOCK,
    AGENT_FLOW_GITFILE_EXCLUDE_BLOCK,
    ensure_agent_flow_git_excludes,
    is_git_index_lock_conflict,
    is_legacy_project_agent_config_path,
)
from hhcortex.runtime.managed_files import (
    go_quote,
    open_workspace_path,
    read_workspace_file,
    write_managed_file,
)
from hhcortex.runtime.materialize import (
    ensure_control_directory,
    materialize_agent_rules,
    materialize_mcp_definitions,
    replace_relative_symlink,
    reset_control_directory,
)
from hhcortex.runtime.workspace_locks import (
    lock_workspace,
    refresh_shared_control_directory,
)
from hhcortex.runtime.workspace_preparation import read_workspace_preparation_status
from hhcortex.runtime.workspace_remove import (
    RECLAIMED_WORKSPACE_PREFIX,
    reclaim_workspace_tree,
    remove_workspace_tree,
)


def _symlink(target: str | Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def test_managed_file_confinement_and_atomic_replace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "dir").mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")

    with pytest.raises(ValueError, match="invalid workspace file path"):
        open_workspace_path(str(ws), str(outside))
    with pytest.raises(ValueError, match="invalid workspace file path"):
        open_workspace_path(str(ws), str(ws))
    base, rel = open_workspace_path(str(ws), str(ws / "dir" / "file.txt"))
    assert base == os.path.abspath(str(ws))
    assert os.path.normpath(rel) == os.path.normpath(os.path.join("dir", "file.txt"))

    target = ws / "dir" / "file.txt"
    write_managed_file(str(ws), str(target), "hello", 0o600)
    assert target.read_bytes() == b"hello"
    assert read_workspace_file(str(ws), str(target)) == b"hello"
    assert [p.name for p in target.parent.iterdir()] == ["file.txt"]
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    write_managed_file(str(ws), str(target), b"replaced", 0o600)
    assert target.read_bytes() == b"replaced"
    assert [p.name for p in target.parent.iterdir()] == ["file.txt"]

    with pytest.raises(RuntimeError, match="not a regular file"):
        write_managed_file(str(ws), str(ws / "dir"), b"x", 0o600)
    with pytest.raises(ValueError, match="invalid workspace file path"):
        write_managed_file(str(ws), str(outside), b"x", 0o600)
    assert outside.read_bytes() == b"outside"


def test_managed_file_replaces_hardlink_and_rejects_symlinks(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "file.txt"
    target.write_bytes(b"old")
    try:
        os.link(target, ws / "hardlink.txt")
    except (OSError, NotImplementedError):
        pass
    else:
        write_managed_file(str(ws), str(target), b"new", 0o600)
        assert target.read_bytes() == b"new"
        assert (ws / "hardlink.txt").read_bytes() == b"old"

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_bytes(b"secret")
    link = ws / "link.txt"
    _symlink(secret, link)
    with pytest.raises(RuntimeError, match="symlink"):
        read_workspace_file(str(ws), str(link))
    with pytest.raises(RuntimeError, match="symlink"):
        write_managed_file(str(ws), str(link), b"pwn", 0o600)
    assert secret.read_bytes() == b"secret"

    control = ws / ".agentflow"
    control_outside = outside / "control"
    (control_outside / "workspace-preparation").mkdir(parents=True)
    (control_outside / "workspace-preparation" / "state.json").write_text(
        json.dumps({"status": "ready", "steps": []}), encoding="utf-8"
    )
    _symlink(control_outside, control)
    state = read_workspace_preparation_status(str(ws))
    assert state.status == "unprepared"


def test_ensure_and_reset_control_directory(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for bad in ("", ".", "..", "a/b", "a\\b"):
        with pytest.raises(RuntimeError, match="invalid AgentFlow control path segment"):
            ensure_control_directory(str(ws), bad)

    def worker() -> str:
        return ensure_control_directory(str(ws), "runtime", "bin")

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(lambda _: worker(), range(64)))
    assert len(set(results)) == 1
    assert os.path.isdir(results[0])
    assert results[0] == str(ws / ".agentflow" / "runtime" / "bin")

    target = ensure_control_directory(str(ws), "scratch")
    (Path(target) / "stale.txt").write_text("old", encoding="utf-8")
    reset = reset_control_directory(str(ws), "scratch")
    assert reset == target
    assert os.path.isdir(reset)
    assert list(Path(reset).iterdir()) == []
    with pytest.raises(RuntimeError, match="missing AgentFlow control directory"):
        reset_control_directory(str(ws))
    os.rmdir(target)
    Path(target).write_text("file", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a real directory"):
        reset_control_directory(str(ws), "scratch")
    Path(target).unlink()
    assert go_quote("a b") == '"a b"'
    assert go_quote('a "b"') == '"a \\"b\\""'


def test_materialize_agent_rules_and_mcp_definitions(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    binding = ws / ".agentflow" / "bindings" / "claude"
    for path in (
        ws / ".agentflow" / "rules",
        ws / ".agentflow" / "mcp",
        binding / "rules",
        binding / "mcp",
    ):
        path.mkdir(parents=True, exist_ok=True)

    high = RuleDefinition(id="r-high", name="High", content="high body", priority=10)
    low = RuleDefinition(id="r-low", name="Low", content="low body", priority=1)
    rules = [low, high]
    lines = materialize_agent_rules(str(ws), str(binding), rules)
    assert rules == [high, low]
    assert lines == ["", "### High", "high body", "", "### Low", "low body"]
    high_file = ws / ".agentflow" / "rules" / "r-high.md"
    assert high_file.read_text(encoding="utf-8") == "high body"
    high_link = binding / "rules" / "r-high.md"
    assert os.path.islink(high_link)
    assert os.readlink(high_link) == os.path.join("..", "..", "..", "rules", "r-high.md")
    assert os.path.samefile(high_link, high_file)
    assert not list((ws / ".agentflow" / "rules").glob(".agentflow-write-*"))

    high.content = "updated body"
    materialize_agent_rules(str(ws), str(binding), [high])
    assert high_file.read_text(encoding="utf-8") == "updated body"
    with pytest.raises(RuntimeError, match="rule id is required"):
        materialize_agent_rules(
            str(ws), str(binding), [RuleDefinition(id="  ", name="Bad", content="", priority=0)]
        )
    (binding / "rules" / "regular.md").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not a symlink"):
        replace_relative_symlink(str(binding / "rules" / "regular.md"), "../../../rules/x.md")
    with pytest.raises(RuntimeError, match="must be relative"):
        replace_relative_symlink(str(binding / "rules" / "abs.md"), str(tmp_path / "absolute.md"))

    server = MCPServerDefinition(id="srv-1", name="Server")
    materialize_mcp_definitions(str(ws), str(binding), [server])
    definition = ws / ".agentflow" / "mcp" / "srv-1.json"
    payload = json.loads(definition.read_text(encoding="utf-8"))
    assert payload["id"] == "srv-1"
    mcp_link = binding / "mcp" / "srv-1.json"
    assert os.path.islink(mcp_link)
    assert os.readlink(mcp_link) == os.path.join("..", "..", "..", "mcp", "srv-1.json")
    assert os.path.samefile(mcp_link, definition)
    with pytest.raises(RuntimeError, match="MCP server id is required"):
        materialize_mcp_definitions(
            str(ws), str(binding), [MCPServerDefinition(id="   ", name="Bad")]
        )


def test_lock_workspace_serializes_same_normalized_path(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    unlock = lock_workspace(str(ws))
    acquired = threading.Event()

    def worker() -> None:
        inner = lock_workspace(str(ws / "."))
        acquired.set()
        inner()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert not acquired.wait(0.05)
    finally:
        unlock()
    assert acquired.wait(2)
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_refresh_shared_control_directory_preserves_and_swaps(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    builds: list[str] = []

    def build_v1(staging: str) -> None:
        builds.append(staging)
        (Path(staging) / "a.txt").write_text("one", encoding="utf-8")

    target = refresh_shared_control_directory(str(ws), build_v1, "shared")
    assert target == str(ws / ".agentflow" / "shared")
    assert (Path(target) / "a.txt").read_text(encoding="utf-8") == "one"
    if os.name == "posix":
        inode = os.stat(target).st_ino
        again = refresh_shared_control_directory(str(ws), build_v1, "shared")
        assert again == target
        assert os.stat(again).st_ino == inode
    else:
        again = refresh_shared_control_directory(str(ws), build_v1, "shared")
        assert again == target
    parent = ws / ".agentflow"
    leftovers = [p.name for p in parent.iterdir() if p.name.startswith(".shared.")]
    assert leftovers == []

    def build_v2(staging: str) -> None:
        (Path(staging) / "b.txt").write_text("two", encoding="utf-8")

    target = refresh_shared_control_directory(str(ws), build_v2, "shared")
    assert sorted(p.name for p in Path(target).iterdir()) == ["b.txt"]
    leftovers = [p.name for p in parent.iterdir() if p.name.startswith(".shared.")]
    assert leftovers == []
    with pytest.raises(ValueError, match="missing AgentFlow control directory"):
        refresh_shared_control_directory(str(ws), build_v1)
    with pytest.raises(ValueError, match="invalid AgentFlow control path segment"):
        refresh_shared_control_directory(str(ws), build_v1, "shared", "..")


def test_workspace_remove_and_reclaim(tmp_path: Path) -> None:
    remove_workspace_tree(str(tmp_path / "missing"))
    single = tmp_path / "single.txt"
    single.write_text("x", encoding="utf-8")
    remove_workspace_tree(str(single))
    assert not single.exists()

    tree = tmp_path / "tree"
    (tree / "nested").mkdir(parents=True)
    read_only = tree / "nested" / "ro.txt"
    read_only.write_text("readonly", encoding="utf-8")
    os.chmod(read_only, stat.S_IREAD)
    try:
        remove_workspace_tree(str(tree))
        assert not tree.exists()
    finally:
        if read_only.exists():
            os.chmod(read_only, stat.S_IWRITE)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    link = tmp_path / "link"
    _symlink(outside, link)
    remove_workspace_tree(str(link))
    assert not link.exists()
    assert (outside / "keep.txt").exists()

    reclaim = tmp_path / "reclaim"
    (reclaim / "sub").mkdir(parents=True)
    (reclaim / "sub" / "f.txt").write_text("x", encoding="utf-8")
    reclaim_workspace_tree(str(reclaim))
    assert not reclaim.exists()
    assert not any(p.name.startswith(RECLAIMED_WORKSPACE_PREFIX) for p in tmp_path.iterdir())
    reclaim_workspace_tree(str(tmp_path / "missing"))


def test_git_isolation_helpers(tmp_path: Path) -> None:
    assert is_git_index_lock_conflict(b"fatal: Unable to create '.git/index.lock': File exists.")
    assert is_git_index_lock_conflict("index.lock: file exists")
    assert not is_git_index_lock_conflict("index.lock")
    assert not is_git_index_lock_conflict(b"")
    assert is_legacy_project_agent_config_path(".claude/skills/a/skill.md")
    assert is_legacy_project_agent_config_path(".codex/config.toml")
    assert is_legacy_project_agent_config_path(".agents/rules")
    assert is_legacy_project_agent_config_path("AGENTS.md")
    assert is_legacy_project_agent_config_path("CLAUDE.md")
    assert not is_legacy_project_agent_config_path(".agentflow/rules/x.md")
    assert not is_legacy_project_agent_config_path("normal.txt")
    assert not is_legacy_project_agent_config_path("../.claude/x")

    dir_ws = tmp_path / "dir-ws"
    (dir_ws / ".git" / "info").mkdir(parents=True)
    exclude = dir_ws / ".git" / "info" / "exclude"
    exclude.write_text("custom-rule", encoding="utf-8")
    ensure_agent_flow_git_excludes(str(dir_ws))
    content = exclude.read_text(encoding="utf-8")
    assert content == "custom-rule\n" + AGENT_FLOW_GIT_EXCLUDE_BLOCK
    ensure_agent_flow_git_excludes(str(dir_ws))
    assert exclude.read_text(encoding="utf-8") == content
    assert (exclude.stat().st_mode & 0o077) == 0 or os.name != "posix"

    file_ws = tmp_path / "file-ws"
    (file_ws / ".agentflow").mkdir(parents=True)
    (file_ws / ".git").write_text("gitdir: ../real-git\n", encoding="utf-8")
    ensure_agent_flow_git_excludes(str(file_ws))
    gitignore = file_ws / ".agentflow" / ".gitignore"
    assert gitignore.read_text(encoding="utf-8") == AGENT_FLOW_GITFILE_EXCLUDE_BLOCK
    ensure_agent_flow_git_excludes(str(file_ws))
    assert gitignore.read_text(encoding="utf-8") == AGENT_FLOW_GITFILE_EXCLUDE_BLOCK


def test_repository_cache_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc.set_repository_cache_root("")
    assert rc.repository_cache_root() == ""
    assert rc.native_sandbox_driver("native")
    assert rc.native_sandbox_driver("seatbelt")
    assert rc.native_sandbox_driver("bwrap")
    assert not rc.native_sandbox_driver("local")
    assert not rc.native_sandbox_driver("docker")
    if os.name == "posix":
        rc.set_repository_cache_root(str(tmp_path))
        root = rc.repository_cache_root()
        assert root.startswith("/tmp/.hhcortex-repository-cache-")
        assert len(root.rsplit("/", 1)[-1]) == 32
        rc.set_repository_cache_root("")
        assert rc.repository_cache_root() == ""
    else:
        rc.set_repository_cache_root(str(tmp_path))
        assert rc.repository_cache_root() == ""

    monkeypatch.setattr(rc, "_repository_cache_root", "/cache-root")
    calls: list[tuple[object, str]] = []
    monkeypatch.setattr(gitwork, "has_workspace_executor", lambda ctx: False)

    def fake_with_cache(ctx, root):
        calls.append((ctx, root))
        return ("cached", ctx, root)

    monkeypatch.setattr(gitwork, "with_repository_cache", fake_with_cache)
    ctx = object()
    assert rc.with_repository_cache_for(ctx, "local") is ctx
    assert rc.with_repository_cache_for(ctx, "") is ctx
    assert rc.with_repository_cache_for(ctx, "native") == ("cached", ctx, "/cache-root")
    assert rc.with_repository_cache_for(ctx, "docker") == ("cached", ctx, "/cache-root")
    assert len(calls) == 2
    monkeypatch.setattr(gitwork, "has_workspace_executor", lambda ctx: True)
    assert rc.with_repository_cache_for(ctx, "native") is ctx

    class FakeSandbox:
        def driver(self) -> str:
            return "local"

    assert rc.with_repository_cache_in(ctx, None) is ctx
    assert rc.with_repository_cache_in(ctx, FakeSandbox()) is ctx


class FakeDockerPreviewSandbox:
    def __init__(self, output: str = "", error: BaseException | None = None) -> None:
        self.output = output
        self.error = error
        self.specs: list[CommandSpec] = []

    def driver(self) -> str:
        return "docker"

    async def exec(self, ctx, spec, sink=None):
        self.specs.append(spec)
        if isinstance(self.output, BaseException):
            raise self.output
        return self.output, self.error


async def test_workspace_preview_service_validation_and_errors() -> None:
    valid_status = WorkspacePreviewServiceRequest(operation="status", name="web", command="")
    with pytest.raises(DomainError, match="服务名必须为"):
        await preview.workspace_preview_service(
            None, FakeDockerPreviewSandbox(), {"operation": "status", "name": "Bad Name"}
        )
    with pytest.raises(DomainError, match="启动预览需要有效的前台命令"):
        await preview.workspace_preview_service(
            None, FakeDockerPreviewSandbox(), {"operation": "start", "name": "web"}
        )
    with pytest.raises(DomainError, match="只有 start 可以指定启动命令"):
        await preview.workspace_preview_service(
            None,
            FakeDockerPreviewSandbox(),
            {"operation": "status", "name": "web", "command": "echo x"},
        )
    with pytest.raises(DomainError, match="start、status 或 stop"):
        await preview.workspace_preview_service(
            None, FakeDockerPreviewSandbox(), {"operation": "bogus", "name": "web"}
        )
    with pytest.raises(RuntimeError, match="持续预览仅支持 Docker 工作区"):
        await preview.workspace_preview_service(None, object(), valid_status)

    sandbox = FakeDockerPreviewSandbox(output='{"name":"web","status":"running"}')
    state = await preview.workspace_preview_service(
        None, sandbox, WorkspacePreviewServiceRequest(operation="status", name="web", command="")
    )
    assert state == WorkspacePreviewServiceState(name="web", status="running")
    spec = sandbox.specs[0]
    assert spec.argv[:2] == ["python3", "-c"]
    assert "status" in spec.argv and "web" in spec.argv

    start_sandbox = FakeDockerPreviewSandbox(output='{"name":"web","status":"starting"}')
    state = await preview.workspace_preview_service(
        None,
        start_sandbox,
        WorkspacePreviewServiceRequest(operation="start", name="web", command="python app.py"),
    )
    assert state.status == "starting"
    assert "python app.py" in start_sandbox.specs[0].argv

    failing = FakeDockerPreviewSandbox(output="some out \n", error=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="操作预览服务 web 失败: boom: some out"):
        await preview.workspace_preview_service(None, failing, valid_status)

    bad_json = FakeDockerPreviewSandbox(output="not-json")
    with pytest.raises(RuntimeError, match="读取预览服务 web 状态失败"):
        await preview.workspace_preview_service(None, bad_json, valid_status)


def test_project_credential_context_and_conflicts() -> None:
    assert pc.with_project_credential_env(None, None) is None
    assert pc.with_project_credential_env(None, {}) is None
    ctx = pc.with_project_credential_env(None, {"API_KEY": "secret"})
    assert pc.project_credential_env_from_context(ctx) == {"API_KEY": "secret"}
    assert pc.project_credential_env_from_context(None) is None
    assert pc.with_project_credential_env(ctx, None) is ctx

    command = CommandSpec(provider="claude", argv=["claude"], environment={"KEEP": "1"})
    updated = pc.sandbox_command_environment(ctx, command, {"PROFILE": "p"})
    assert updated is not command
    assert updated.environment == {"KEEP": "1"}
    assert updated.project_credential_env == {"API_KEY": "secret"}
    assert command.project_credential_env == {}
    assert command.environment == {"KEEP": "1"}
    updated.environment["MUTATED"] = "x"
    assert "MUTATED" not in command.environment

    with pytest.raises(RuntimeError, match="项目凭据环境变量 API_KEY 与沙箱配置或执行器冲突"):
        pc.sandbox_command_environment(ctx, command, {"api_key": "profile"})
    conflict_cmd = CommandSpec(provider="claude", environment={"API_KEY": "cmd"})
    with pytest.raises(RuntimeError, match="项目凭据环境变量 API_KEY 与沙箱配置或执行器冲突"):
        pc.sandbox_command_environment(ctx, conflict_cmd, {})
    bad_name = pc.with_project_credential_env(None, {"BAD NAME": "x"})
    with pytest.raises(DomainError, match="环境变量名无效"):
        pc.sandbox_command_environment(bad_name, command, {})
    reserved = pc.with_project_credential_env(None, {"PATH": "/tmp"})
    with pytest.raises(DomainError, match="由沙箱保留"):
        pc.sandbox_command_environment(reserved, command, {})

    otel_cmd = CommandSpec(provider="claude", environment={"OTEL_LOG_TOOL_DETAILS": "1"})
    otel_updated = pc.sandbox_command_environment(ctx, otel_cmd, {})
    assert otel_updated.environment["OTEL_LOG_TOOL_DETAILS"] == "0"

    plain = pc.sandbox_command_environment(None, command, None)
    assert plain.environment == {"KEEP": "1"}
    assert plain.project_credential_env == {}


def test_project_credentials_deepseek_and_codex_shell_policy() -> None:
    ctx = pc.with_project_credential_env(None, {"B": "2", "A": "1"})
    dsh = pc.sandbox_command_environment(ctx, CommandSpec(provider="dsh"), {})
    assert dsh.environment["AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS"] == "A,B"
    isolated = pc.sandbox_command_environment(
        ctx, CommandSpec(provider="dsh", network_isolated=True), {}
    )
    assert isolated.environment["AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS"] == ""
    try:
        from hhcortex.runtime.agent_cli import AGENT_CLI_DEEP_SEEK
    except ImportError:
        AGENT_CLI_DEEP_SEEK = None
    if AGENT_CLI_DEEP_SEEK:
        other = pc.sandbox_command_environment(
            ctx, CommandSpec(provider=AGENT_CLI_DEEP_SEEK), {}
        )
        assert other.environment["AGENTFLOW_PROJECT_CREDENTIAL_ENV_KEYS"] == "A,B"

    codex_env = {
        "AGENTFLOW_GIT_HOSTS": "github.com",
        "AGENTFLOW_SESSION_GATEWAY": "http://gw",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    codex = CommandSpec(
        provider="codex",
        credential_bindings=[BIND_GIT],
        environment=dict(codex_env),
        argv=["codex", "exec", "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"],
    )
    codex_ctx = pc.with_project_credential_env(None, {"PROJECT_TOKEN": "x"})
    shell = pc.sandbox_command_environment(codex_ctx, codex, {})
    assert 'shell_environment_policy.inherit="all"' in shell.argv
    include = next(
        item for item in shell.argv if item.startswith("shell_environment_policy.include_only=")
    )
    names = json.loads(include.split("=", 1)[1])
    for expected in (
        "PROJECT_TOKEN",
        "AGENTFLOW_GIT_HOSTS",
        "AGENTFLOW_SESSION_GATEWAY",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_NOSYSTEM",
        "HOME",
        "PATH",
    ):
        assert expected in names
    assert shell.argv[0] == "codex" and shell.argv[-1] == "prompt"
    assert shell.argv.count("-c") == 2

    codex.project_credential_env = {"PROJECT_TOKEN": "x"}
    already_isolated = with_codex_shell_credentials(codex.copy())
    assert already_isolated.argv[0] == "codex"

    plain_codex = CommandSpec(
        provider="codex",
        credential_bindings=[BIND_GIT],
        environment=dict(codex_env),
        argv=["codex", "exec", "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"],
    )
    no_creds = with_codex_shell_credentials(plain_codex)
    assert no_creds.argv == ["codex", "exec", "-c", 'shell_environment_policy.inherit="all"',
                             "-c", no_creds.argv[5], "prompt"]

    blocked = CommandSpec(
        provider="codex",
        credential_bindings=[BIND_GIT],
        environment=dict(codex_env),
        argv=["codex", "-c", 'shell_environment_policy.include_only=["PATH"]', "prompt"],
    )
    assert with_codex_shell_credentials(blocked).argv == [
        "codex",
        "-c",
        'shell_environment_policy.include_only=["PATH"]',
        "prompt",
    ]
    isolated_codex = CommandSpec(
        provider="codex",
        credential_bindings=[BIND_GIT],
        environment=dict(codex_env),
        network_isolated=True,
        argv=["codex", "exec", "-c", CODEX_CORE_SHELL_ENVIRONMENT, "prompt"],
    )
    assert with_codex_shell_credentials(isolated_codex).argv == [
        "codex",
        "exec",
        "-c",
        CODEX_CORE_SHELL_ENVIRONMENT,
        "prompt",
    ]
    claude = CommandSpec(provider="claude", argv=["claude"])
    assert with_codex_shell_credentials(claude).argv == ["claude"]


def test_project_credential_redactor_masks_plain_and_json() -> None:
    assert pc.project_credential_redactor(None) is None
    assert pc.project_credential_redactor({}) is None
    redactor = pc.project_credential_redactor(
        {"PIN": "839265", "MULTI": "alpha\nbeta", "QUOTED": 'say "hi"'}
    )
    assert redactor is not None
    line = 'PIN:839265 multi alpha beta quoted say "hi"'
    redacted = redactor(line)
    assert "839265" not in redacted
    assert "alpha" not in redacted
    assert "beta" not in redacted
    assert "say" not in redacted
    assert "[redacted]" in redacted

    payload = json.dumps({"pin": "839265", "items": ["alpha", "safe"]})
    masked = redactor(payload)
    assert " " not in masked
    parsed = json.loads(masked)
    assert parsed == {"pin": "[redacted]", "items": ["[redacted]", "safe"]}
    plain_json = redactor('{"other": "value"}')
    assert plain_json == '{"other": "value"}'


def test_extra_credentials_registry_and_spec_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extra, "_extra_credential_sources", [])
    assert extra.extra_run_credentials(5) is None
    extra.register_extra_credential_source(None)
    assert extra.extra_run_credentials(5) is None

    seen: list[int] = []

    def first(user_id: int) -> dict[str, str]:
        seen.append(user_id)
        return {"A": "1", "B": "one"} if user_id == 7 else {}

    def second(user_id: int) -> dict[str, str]:
        if user_id == 7:
            return {"B": "two", "C": "3"}
        return {"C": str(user_id)}

    extra.register_extra_credential_source(first)
    extra.register_extra_credential_source(second)
    assert extra.extra_run_credentials(7) == {"A": "1", "B": "two", "C": "3"}
    assert extra.extra_run_credentials(8) == {"C": "8"}
    assert seen == [7, 8]

    assert extra.missing_extra_credential_kinds(None, None) is None
    assert extra.missing_extra_credential_kinds({}, None) is None
    assert extra.missing_extra_credential_kinds({"A": "Zeta", "B": "Alpha", "C": "  "}, {"Alpha": "ok"}) == [
        "Zeta"
    ]
    assert extra.missing_extra_credential_kinds({"A": "Zeta", "B": "Alpha"}, None) == [
        "Alpha",
        "Zeta",
    ]
    assert extra.missing_extra_credential_kinds({"A": " Alpha "}, {"Alpha": "ok"}) is None

    spec = CommandSpec(credential_bindings=["git"], extra_credential_env={})
    creds = RunCredentials(extra={"Extra": "secret"})
    assert extra.command_spec_with_credential_env(spec, {}, creds) is spec
    bound = extra.command_spec_with_credential_env(spec, {"API_TOKEN": "Extra"}, creds)
    assert bound is not spec
    assert bound.credential_bindings == ["git", "extra"]
    assert bound.extra_credential_env == {"API_TOKEN": "Extra"}
    assert spec.credential_bindings == ["git"]
    assert spec.extra_credential_env == {}

    with pytest.raises(RuntimeError, match="需求责任人未配置凭证 Extra，请先在个人配置中保存"):
        extra.command_spec_with_credential_env(
            spec, {"API_TOKEN": "Extra"}, RunCredentials(extra={"Other": "x"})
        )
    with pytest.raises(
        RuntimeError, match="需求责任人未配置凭证 Alpha、Zeta，请先在个人配置中保存"
    ):
        extra.command_spec_with_credential_env(
            spec, {"A": "Zeta", "B": "Alpha"}, RunCredentials(extra={})
        )