"""Workspace checkpoint entry headers, restore entries, exclusions, and tracking.

The existing
``test_runtime_workspace_checkpoint.py`` already covers the main round-trip,
atomic rejection, external symlink, replacement, race rollback, and
context-cancel cases; this file adds the entry-level, exclusion-matrix, git
tracking, timeout, and overflow scenarios that were still missing.
"""

from __future__ import annotations

import io
import os
import shutil
import socket
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

from hhcortex.runtime import workspace_checkpoint as wc

NO_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _symlink(target: str, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Checkpoint Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Checkpoint Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
    )
    return env


def _run_git(directory: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(directory), *args],
        env=_git_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (args, result.stdout)
    return result.stdout or ""


def test_checkpoint_exclusion_names() -> None:
    cases = [
        ("src/main.go", False, False),
        (".agentflow", True, True),
        ("repo/.agentflow/token", True, True),
        ("a/node_modules/x.js", True, False),
        ("pkg/.cache/blob", True, False),
        ("py/__pycache__/m.pyc", True, False),
        (".zvec-grep/index", True, False),
        ("deep/.zvec-grep", True, False),
        ("app/.next/server/chunk.js", True, False),
        (".cache2/file", False, False),
        ("my_node_modules/a", False, False),
        ("docs/.agentflow.md", False, False),
    ]
    for path, capture, restore in cases:
        assert wc.checkpoint_excluded(path) is capture, path
        assert wc.checkpoint_restore_excluded(path) is restore, path


def test_checkpoint_excluded_names_do_not_alias_restore_names() -> None:
    assert len(wc.CHECKPOINT_RESTORE_EXCLUDED_NAMES) == 1
    assert len(wc.CHECKPOINT_EXCLUDED_NAMES) == 6
    assert wc.checkpointRestoreExcludedNames == wc.CHECKPOINT_RESTORE_EXCLUDED_NAMES
    assert wc.checkpointExcludedNames == wc.CHECKPOINT_EXCLUDED_NAMES


def test_checkpoint_entry_header_normalizes_entries(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "dir").mkdir(parents=True)
    (root / "dir" / "file.txt").write_bytes(b"hello")
    _symlink("/outside/target", root / "link")

    for path, linkname, size in (
        ("dir", "", 0),
        (os.path.join("dir", "file.txt"), "", 5),
        ("link", "/outside/target", 0),
    ):
        info = os.lstat(root / path)
        header = wc._checkpoint_entry_header(str(root), path, info)
        assert header.name == path.replace("\\", "/")
        assert header.linkname == linkname
        assert header.size == size
        assert header.uid == 0
        assert header.gid == 0
        assert header.uname == ""
        assert header.gname == ""


def test_checkpoint_entry_header_rejects_special_files(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    sock_path = root / "sock"
    if hasattr(socket, "AF_UNIX"):
        listener = None
        try:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(sock_path))
            info = os.lstat(sock_path)
            with pytest.raises(RuntimeError, match="unsupported checkpoint file: sock"):
                wc._checkpoint_entry_header(str(root), "sock", info)
            return
        except OSError:
            pass
        finally:
            if listener is not None:
                listener.close()
    # Host Python on win32 may not expose AF_UNIX; reject a synthetic socket
    # stat result through the same entry-header validation path.
    info = os.stat_result((stat.S_IFSOCK | 0o600, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    with pytest.raises(RuntimeError, match="unsupported checkpoint file: sock"):
        wc._checkpoint_entry_header(str(root), "sock", info)


@pytest.mark.asyncio
async def test_workspace_checkpoint_rejects_file_truncated_during_copy(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    path = root / "a.txt"
    # The payload must exceed tarfile's stream buffer so the first gzip/tar
    # write flushes while the file is still being copied.
    path.write_bytes(b"payload" * 10000)
    archive = bytearray()
    first_write = True

    class Writer:
        def write(self, data: bytes) -> int:
            nonlocal first_write
            # Python's GzipFile writes its 10-byte header during construction,
            # before the workspace walk starts; truncate on the first subsequent write,
            # after the entry header was prepared, to match the expected stream.
            if first_write and len(archive) >= 10:
                first_write = False
                os.truncate(path, 1)
            archive.extend(data)
            return len(data)

        def flush(self) -> None:
            return None

    # A file that shrinks after its header was written makes tarfile report
    # the same short-copy condition as OSError.
    with pytest.raises(OSError, match="unexpected end of data"):
        await wc.create_workspace_checkpoint_to(str(root), Writer())


def test_restore_checkpoint_entry_materializes_entry_types(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()

    directory = tarfile.TarInfo("a/b")
    directory.type = tarfile.DIRTYPE
    directory.mode = 0o750
    wc._restore_checkpoint_entry(str(base), "a/b", directory, io.BytesIO(b""))
    assert (base / "a" / "b").is_dir()

    body = b"hello"
    regular = tarfile.TarInfo("nested/file.txt")
    regular.type = tarfile.REGTYPE
    regular.mode = 0o640
    regular.size = len(body)
    wc._restore_checkpoint_entry(
        str(base),
        "nested/file.txt",
        regular,
        io.BytesIO(body + b"trailing"),
    )
    assert (base / "nested" / "file.txt").read_bytes() == body

    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "../outside"
    try:
        wc._restore_checkpoint_entry(str(base), "link", link, io.BytesIO(b""))
        target = os.readlink(base / "link")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    assert target == "../outside"


def test_restore_checkpoint_entry_rejects_invalid_entries(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()

    unsupported = tarfile.TarInfo("dev")
    unsupported.type = tarfile.CHRTYPE
    with pytest.raises(RuntimeError, match="^unsupported checkpoint entry$"):
        wc._restore_checkpoint_entry(str(base), "dev", unsupported, io.BytesIO(b""))

    header = tarfile.TarInfo("dup")
    header.type = tarfile.REGTYPE
    header.mode = 0o600
    header.size = 1
    wc._restore_checkpoint_entry(str(base), "dup", header, io.BytesIO(b"x"))
    with pytest.raises(FileExistsError):
        wc._restore_checkpoint_entry(str(base), "dup", header, io.BytesIO(b"y"))

    short = tarfile.TarInfo("short")
    short.type = tarfile.REGTYPE
    short.mode = 0o600
    short.size = 10
    with pytest.raises(RuntimeError, match="unexpected EOF"):
        wc._restore_checkpoint_entry(str(base), "short", short, io.BytesIO(b"abc"))


@NO_GIT
@pytest.mark.asyncio
async def test_workspace_checkpoint_preserves_tracked_files_under_excluded_dirs_while_skipping_untracked(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    repo = root / "repo"
    repo.mkdir(parents=True)

    def write(rel: str, body: str) -> None:
        full = root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_bytes(body.encode("utf-8"))

    _run_git(repo, "init", "-q", "-b", "main")
    write("repo/web/vscode-web/node_modules/@microsoft/1ds/dist/ms.core.min.js", "v1\n")
    write("repo/web/vscode-web/node_modules/pkg/target.txt", "target\n")
    write("repo/assets/.cache/manifest.json", '{"ok":true}\n')
    write("repo/py/__pycache__/keep.pyc", "pyc-tracked")
    write("repo/app/.next/keep.txt", "tracked")
    write("repo/.agentflow/committed-secret", "must-never-capture")
    link_path = repo / "web/vscode-web/node_modules/@microsoft/link"
    _symlink("../pkg/target.txt", link_path)
    _run_git(
        repo,
        "add",
        "-f",
        "web/vscode-web/node_modules/@microsoft/1ds/dist/ms.core.min.js",
        "web/vscode-web/node_modules/pkg/target.txt",
        "web/vscode-web/node_modules/@microsoft/link",
        "assets/.cache/manifest.json",
        "py/__pycache__/keep.pyc",
        "app/.next/keep.txt",
        ".agentflow/committed-secret",
    )
    _run_git(repo, "commit", "-qm", "track vendored assets")

    write("repo/web/vscode-web/node_modules/@microsoft/1ds/dist/ms.core.min.js", "v2-modified\n")
    write("repo/web/vscode-web/node_modules/staged.js", "staged\n")
    _run_git(repo, "add", "-f", "web/vscode-web/node_modules/staged.js")

    write("repo/chatbot/node_modules/huge/index.js", "npm-dep\n")
    write("repo/web/vscode-web/node_modules/untracked/dep.js", "untracked-dep\n")
    write("repo/assets/.cache/ephemeral.bin", "tmp")
    write("repo/py/__pycache__/ephemeral.pyc", "tmp")
    write("repo/.zvec-grep/index", "idx")
    write("repo/app/.next/server/chunk-1.js", "generated")
    write(".agentflow/auth/token", "host-secret")

    archive = await wc.create_workspace_checkpoint(str(root))
    dest = tmp_path / "restored"
    await wc.restore_workspace_checkpoint(str(dest), archive)

    want_preserved = {
        "repo/web/vscode-web/node_modules/@microsoft/1ds/dist/ms.core.min.js": b"v2-modified\n",
        "repo/web/vscode-web/node_modules/pkg/target.txt": b"target\n",
        "repo/web/vscode-web/node_modules/staged.js": b"staged\n",
        "repo/assets/.cache/manifest.json": b'{"ok":true}\n',
        "repo/py/__pycache__/keep.pyc": b"pyc-tracked",
        "repo/app/.next/keep.txt": b"tracked",
    }
    for rel, want in want_preserved.items():
        assert (dest / rel).read_bytes() == want, rel
    assert os.readlink(dest / "repo/web/vscode-web/node_modules/@microsoft/link") == "../pkg/target.txt"

    for excluded in (
        "repo/chatbot/node_modules",
        "repo/web/vscode-web/node_modules/untracked",
        "repo/assets/.cache/ephemeral.bin",
        "repo/py/__pycache__/ephemeral.pyc",
        "repo/.zvec-grep",
        "repo/app/.next/server",
        "repo/.agentflow",
        ".agentflow",
    ):
        assert not os.path.lexists(dest / excluded), excluded

    status = _run_git(dest / "repo", "status", "--short")
    for line in status.strip().splitlines():
        stripped = line.strip()
        if stripped.startswith("D ") and ".agentflow/" not in line:
            pytest.fail(f"restored repo has missing tracked file {line!r}\nfull status:\n{status}")


@pytest.mark.asyncio
async def test_checkpoint_git_tracker_timeouts_degrade_to_untracked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    repo = root / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    (repo / ".git" / "index").write_bytes(b"")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_bytes(b"tracked")
    (repo / "app.txt").write_bytes(b"app")

    monkeypatch.setattr(wc, "checkpoint_git_index_timeout", 0.1)
    if os.name == "posix":
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_git = bin_dir / "git"
        fake_git.write_bytes(b"#!/bin/sh\nsleep 10\n")
        os.chmod(fake_git, 0o755)
        monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    else:
        # Windows cannot execute a POSIX shell script named ``git`` without
        # an extension; simulate the timeout raised by the same git call.
        real_run = subprocess.run

        def fake_run(argv: object, **kwargs: object) -> object:
            args = list(argv) if isinstance(argv, (list, tuple)) else [str(argv)]
            if "ls-files" in args:
                assert kwargs.get("timeout") == pytest.approx(0.1)
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
            return real_run(argv, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake_run)

    archive = await wc.create_workspace_checkpoint_context(None, str(root))
    dest = tmp_path / "restored"
    await wc.restore_workspace_checkpoint(str(dest), archive)
    assert (dest / "repo" / "app.txt").read_bytes() == b"app"
    assert not os.path.lexists(dest / "repo" / "node_modules" / "pkg" / "index.js")


@pytest.mark.asyncio
async def test_checkpoint_git_tracker_overflow_and_context_cancel(tmp_path: Path) -> None:
    buf = wc._CheckpointLimitedBuffer(limit=4)
    with pytest.raises(RuntimeError):
        buf.write(b"hello")
    assert buf.overflow

    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_bytes(b"data")

    class CancelledContext:
        cancelled = True

    with pytest.raises(RuntimeError, match="context canceled"):
        await wc.create_workspace_checkpoint_context(CancelledContext(), str(root))
