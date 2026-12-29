"""Overlap notes:
- ``test_managed_file_replaces_hardlink_and_restricts_permissions`` extends
  ``test_runtime_workspace_misc.py::test_managed_file_replaces_hardlink_and_rejects_symlinks``
  with the POSIX mode restriction check (Windows only exposes the read-only bit).
- ``test_workspace_preparation_does_not_read_outside_state`` overlaps
  ``test_runtime_workspace_misc.py::test_managed_file_replaces_hardlink_and_rejects_symlinks``.
- ``test_terminal_home_cleanup_restricts_legacy_paths`` overlaps
  ``test_runtime_workspace_terminal.py::test_remove_terminal_home_legacy_and_rejects_arbitrary_paths``.
- ``test_control_directory_concurrent_creation`` overlaps
  ``test_runtime_workspace_misc.py::test_ensure_and_reset_control_directory``.
"""

from __future__ import annotations

import concurrent.futures
import os
import stat
import tempfile
import threading
from pathlib import Path

import pytest

from hhcortex.domain.models import MCPFileRef, MCPServerDefinition
from hhcortex.domain.user import DomainError
from hhcortex.runtime.command_binding import write_git_askpass
from hhcortex.runtime.git_isolation import ensure_agent_flow_git_excludes
from hhcortex.runtime.managed_files import read_workspace_file, write_managed_file
from hhcortex.runtime.materialize import ensure_control_directory
from hhcortex.runtime.mcp_call import prepare_mcp_call
from hhcortex.runtime.mcp_provision import materialize_mcp_files
from hhcortex.runtime.workspace_preparation import read_workspace_preparation_status
from hhcortex.runtime.workspace_terminal_sandbox import remove_terminal_home


def _symlink(target: str | Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _put_security_fixture(path: str | Path, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))
    os.chmod(target, 0o600)


def _check_security_fixture(path: str | Path, want: str) -> None:
    got = Path(path).read_bytes()
    assert got == want.encode("utf-8")


@pytest.mark.parametrize("kind", ["outside", "parent", "file"])
def test_managed_file_rejects_escapes_and_symlinks(tmp_path: Path, kind: str) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    victim = outside / "keep"
    _put_security_fixture(victim, "keep")
    target = victim
    if kind == "parent":
        _symlink(outside, workspace / "link")
        target = workspace / "link" / "keep"
    elif kind == "file":
        target = workspace / "link"
        _symlink(victim, target)
    with pytest.raises((ValueError, RuntimeError)):
        write_managed_file(str(workspace), str(target), b"bad", 0o700)
    with pytest.raises((ValueError, RuntimeError)):
        read_workspace_file(str(workspace), str(target))
    _check_security_fixture(victim, "keep")


def test_managed_file_replaces_hardlink_and_restricts_permissions(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    victim = tmp_path / "outside" / "keep"
    _put_security_fixture(victim, "keep")
    target = workspace / "managed"
    try:
        os.link(victim, target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    os.chmod(target, 0o777)
    write_managed_file(str(workspace), str(target), b"new", 0o600)
    _check_security_fixture(victim, "keep")
    _check_security_fixture(target, "new")
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "rel",
    [".git", ".git/info", ".git/info/exclude", ".agentflow", ".agentflow/.gitignore"],
)
def test_git_excludes_reject_symlinks(tmp_path: Path, rel: str) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    target = workspace / Path(rel)
    if rel in (".agentflow", ".agentflow/.gitignore"):
        _put_security_fixture(workspace / ".git", "gitdir: unused\n")
    target.parent.mkdir(parents=True, exist_ok=True)
    victim: Path = outside
    is_file = rel in (".git/info/exclude", ".agentflow/.gitignore")
    if is_file:
        victim = outside / "keep"
        _put_security_fixture(victim, "keep")
    _symlink(victim, target)
    with pytest.raises((ValueError, RuntimeError)):
        ensure_agent_flow_git_excludes(str(workspace))
    if is_file:
        _check_security_fixture(victim, "keep")
    assert not (outside / "info").exists()
    assert not (outside / ".gitignore").exists()


@pytest.mark.parametrize("name", ["../escape", "/escape", "sub/../../escape"])
def test_mcp_files_reject_unsafe_paths_before_deleting(tmp_path: Path, name: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    old = workspace / ".agentflow" / "mcp" / "server" / "old"
    _put_security_fixture(old, "old")
    server = MCPServerDefinition(id="server", file_refs=[MCPFileRef(path=name)])
    with pytest.raises(DomainError):
        materialize_mcp_files(
            str(workspace), server, "server", {name: b"bad"}, "hash"
        )
    _check_security_fixture(old, "old")


@pytest.mark.parametrize(
    "rel",
    [
        ".agentflow",
        ".agentflow/mcp",
        ".agentflow/mcp/server",
        ".agentflow/runtime/mcp-sources",
        ".agentflow/runtime/mcp-sources/server.sha256",
    ],
)
def test_mcp_files_reject_symlinked_trees_and_markers(tmp_path: Path, rel: str) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    target = workspace / Path(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    victim: Path = outside
    if rel.endswith(".sha256"):
        victim = outside / "marker"
        _put_security_fixture(victim, "hash")
    keep = outside / "keep"
    _put_security_fixture(keep, "keep")
    _symlink(victim, target)
    server = MCPServerDefinition(
        id="server", file_refs=[MCPFileRef(path="sub/main.py")]
    )
    with pytest.raises((ValueError, RuntimeError)):
        materialize_mcp_files(
            str(workspace), server, "server", {"sub/main.py": b"bad"}, "hash"
        )
    _check_security_fixture(keep, "keep")
    assert not (outside / "sub" / "main.py").exists()


@pytest.mark.parametrize(
    "rel",
    [
        ".agentflow",
        ".agentflow/runtime",
        ".agentflow/runtime/mcp-servers.json",
        ".agentflow/runtime/bin/agentflow-helper",
        ".agentflow/runtime/bin/agentflow",
    ],
)
async def test_prepare_mcp_call_rejects_symlinks(tmp_path: Path, rel: str) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    target = workspace / Path(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    victim: Path = outside
    if rel not in (".agentflow", ".agentflow/runtime"):
        victim = outside / "keep"
        _put_security_fixture(victim, "keep")
    _symlink(victim, target)
    with pytest.raises((ValueError, RuntimeError)):
        await prepare_mcp_call(None, None, str(workspace), [])
    if victim != outside:
        _check_security_fixture(victim, "keep")
    if rel == ".agentflow":
        assert not (outside / "runtime").exists()


def test_git_askpass_rejects_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / ".agentflow" / "runtime" / "git-askpass"
    target.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "outside" / "keep"
    _put_security_fixture(victim, "keep")
    _symlink(victim, target)
    with pytest.raises((ValueError, RuntimeError)):
        write_git_askpass(str(workspace), str(target))
    _check_security_fixture(victim, "keep")


def test_workspace_preparation_does_not_read_outside_state(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    _put_security_fixture(
        outside / "workspace-preparation" / "state.json",
        '{"status":"ready"}',
    )
    _symlink(outside, workspace / ".agentflow")
    state = read_workspace_preparation_status(str(workspace))
    assert state.status == "unprepared"


def test_terminal_home_cleanup_restricts_legacy_paths(tmp_path: Path) -> None:
    victim = tmp_path / "outside" / "keep"
    _put_security_fixture(victim, "keep")
    with pytest.raises(RuntimeError):
        remove_terminal_home(str(victim.parent))
    _check_security_fixture(victim, "keep")

    home = Path(tempfile.mkdtemp(prefix="agentflow-terminal-home-"))
    try:
        _put_security_fixture(home / "data", "temporary")
        remove_terminal_home(str(home))
        assert not home.exists()
    finally:
        if home.exists():
            remove_terminal_home(str(home))


def test_control_directory_concurrent_creation(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    barrier = threading.Barrier(64)

    def worker() -> str:
        barrier.wait()
        return ensure_control_directory(str(workspace), "runtime", "bin")

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        results = list(pool.map(lambda _: worker(), range(64)))
    assert len(set(results)) == 1
    assert os.path.isdir(results[0])
