"""Workspace checkpoint archive creation, validation, and restore tests."""

from __future__ import annotations

import gzip
import io
import os
import tarfile
from pathlib import Path

import pytest

from hhcortex.runtime.workspace_checkpoint import (
    checkpoint_excluded,
    checkpoint_path,
    checkpoint_restore_excluded,
    create_workspace_checkpoint,
    create_workspace_checkpoint_context,
    create_workspace_checkpoint_to,
    empty_workspace_checkpoint,
    replace_restored_workspace_with_race_hook,
    restore_workspace_checkpoint,
    validate_workspace_checkpoint,
    workspace_dir_has_content,
)


def _symlink(target: str, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _make_checkpoint(entries: list[tuple[str, str, bytes | str]]) -> bytes:
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as zipped, tarfile.open(
        fileobj=zipped, mode="w|", format=tarfile.PAX_FORMAT
    ) as writer:
        for name, kind, extra in entries:
            header = tarfile.TarInfo(name)
            if kind == "file":
                payload = extra if isinstance(extra, bytes) else extra.encode()
                header.type = tarfile.REGTYPE
                header.mode = 0o600
                header.size = len(payload)
                writer.addfile(header, io.BytesIO(payload))
            elif kind == "dir":
                header.type = tarfile.DIRTYPE
                header.mode = 0o700
                writer.addfile(header)
            elif kind == "symlink":
                header.type = tarfile.SYMTYPE
                header.linkname = str(extra)
                writer.addfile(header)
            elif kind == "hardlink":
                header.type = tarfile.LNKTYPE
                header.linkname = str(extra)
                writer.addfile(header)
            else:
                raise ValueError(kind)
    return out.getvalue()


@pytest.mark.asyncio
async def test_checkpoint_round_trip_excludes_caches_and_secrets(tmp_path: Path) -> None:
    root = tmp_path / "src"
    files = {
        "README.md": b"uncommitted\n",
        "src/tool.sh": b"#!/bin/sh\n",
        "binary": bytes([0, 255, 1]),
        ".git/HEAD": b"ref: refs/heads/main\n",
        ".agentflow/auth/token": b"secret",
        "node_modules/huge": b"cache",
    }
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        if name == "src/tool.sh":
            os.chmod(path, 0o755)
    _symlink("src/tool.sh", root / "link")

    archive = await create_workspace_checkpoint(str(root))
    await validate_workspace_checkpoint(archive)
    dest = tmp_path / "restored"
    await restore_workspace_checkpoint(str(dest), archive)

    for name in ("README.md", "src/tool.sh", "binary", ".git/HEAD"):
        assert (dest / name).read_bytes() == files[name]
    assert not (dest / ".agentflow").exists()
    assert not (dest / "node_modules").exists()
    assert os.readlink(dest / "link") == "src/tool.sh"
    if os.name == "posix":
        assert os.stat(dest / "src/tool.sh").st_mode & 0o100

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        await restore_workspace_checkpoint(str(dest), archive)


@pytest.mark.asyncio
async def test_checkpoint_handles_entries_removed_during_capture(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    for name in ("a-opened.txt", "b-expired.txt"):
        (root / name).write_text(name)

    archive = bytearray()
    first_write = True

    class Writer:
        def write(self, data: bytes) -> int:
            nonlocal first_write
            if first_write and archive:
                first_write = False
            if not archive and first_write:
                first_write = False
                targets = ["b-expired.txt"]
                if os.name == "posix":
                    targets.append("a-opened.txt")
                for name in targets:
                    try:
                        os.remove(root / name)
                    except OSError:
                        pass
            archive.extend(data)
            return len(data)

        def flush(self) -> None:
            return None

    await create_workspace_checkpoint_to(str(root), Writer())
    dest = tmp_path / "restored"
    await restore_workspace_checkpoint(str(dest), bytes(archive))
    assert (dest / "a-opened.txt").read_text() == "a-opened.txt"
    assert not (dest / "b-expired.txt").exists()


@pytest.mark.asyncio
async def test_checkpoint_rejects_unsafe_and_corrupt_archives_atomically(tmp_path: Path) -> None:
    good = empty_workspace_checkpoint()
    bad = bytearray(good)
    bad[len(bad) - 5] ^= 0xFF
    cases = {
        "traversal": _make_checkpoint([("../escape", "file", b"")]),
        "absolute": _make_checkpoint([("/escape", "file", b"")]),
        "symlink-parent": _make_checkpoint([("link", "symlink", "../escape"), ("link/pwned", "file", b"")]),
        "secret": _make_checkpoint([(".agentflow/token", "file", b"")]),
        "duplicate": _make_checkpoint([("file", "file", b""), ("file", "file", b"")]),
        "hardlink": _make_checkpoint([("link", "hardlink", "escape")]),
        "truncated": good[: len(good) - 4],
        "checksum": bytes(bad),
        "not-gzip": b"not-gzip",
    }
    for name, data in cases.items():
        parent = tmp_path / name
        parent.mkdir()
        dest = parent / "workspace"
        with pytest.raises((RuntimeError, ValueError, OSError, EOFError)):
            await restore_workspace_checkpoint(str(dest), data)
        assert not dest.exists(), name
        assert list(parent.iterdir()) == [], name


@pytest.mark.asyncio
async def test_checkpoint_preserves_external_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "src"
    links = {
        "server/.claude/skills": "/workdir/Users/dev/skills",
        "tools/run/app": "../../../outside/app",
        "local": "server",
    }
    for name, target in links.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _symlink(target, path)
    archive = await create_workspace_checkpoint(str(root))
    await validate_workspace_checkpoint(archive)
    dest = tmp_path / "restored"
    await restore_workspace_checkpoint(str(dest), archive)
    for name, target in links.items():
        assert os.readlink(dest / name) == target


@pytest.mark.asyncio
@pytest.mark.parametrize("link_target", ["absolute", "relative"])
async def test_checkpoint_never_writes_through_external_symlinks(tmp_path: Path, link_target: str) -> None:
    parent = tmp_path / link_target
    parent.mkdir()
    outside = parent / "outside"
    outside.mkdir()
    target = str(outside) if link_target == "absolute" else "../outside"
    entries = [
        ("pwned", "file", b""),
        ("sub/pwned", "file", b""),
        ("sub", "dir", b""),
    ]
    for index, (name, kind, extra) in enumerate(entries):
        data = _make_checkpoint([("link", "symlink", target), ("link/" + name, kind, extra)])
        dest = parent / f"workspace-{index}"
        with pytest.raises((RuntimeError, ValueError, OSError, EOFError)):
            await restore_workspace_checkpoint(str(dest), data)
        assert not dest.exists()
        assert list(outside.iterdir()) == []
        assert sorted(p.name for p in parent.iterdir()) == ["outside"]


@pytest.mark.asyncio
async def test_checkpoint_replaces_empty_and_runtime_only_directory(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.txt").write_text("restored")
    archive = await create_workspace_checkpoint(str(src))

    empty = tmp_path / "empty"
    empty.mkdir()
    await restore_workspace_checkpoint(str(empty), archive)
    assert (empty / "app.txt").read_text() == "restored"

    agentflow_only = tmp_path / "agentflow_only"
    hook = agentflow_only / ".agentflow" / "hooks" / "pre.json"
    hook.parent.mkdir(parents=True)
    hook.write_text("{}")
    await restore_workspace_checkpoint(str(agentflow_only), archive)
    assert (agentflow_only / "app.txt").read_text() == "restored"
    assert not (agentflow_only / ".agentflow").exists()

    corrupt = tmp_path / "corrupt"
    marker = corrupt / ".agentflow" / "hooks" / "pre.json"
    marker.parent.mkdir(parents=True)
    marker.write_text("keep")
    with pytest.raises((RuntimeError, ValueError, OSError, EOFError)):
        await restore_workspace_checkpoint(str(corrupt), b"not-gzip")
    assert marker.read_text() == "keep"

    real = tmp_path / "real"
    real.mkdir()
    existing = real / "surviving.txt"
    existing.write_text("survive")
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        await restore_workspace_checkpoint(str(real), archive)
    assert existing.read_text() == "survive"


@pytest.mark.asyncio
async def test_checkpoint_context_cancel_and_bad_sizes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("data")

    class CancelledContext:
        cancelled = True

    with pytest.raises(RuntimeError, match="context canceled"):
        await create_workspace_checkpoint_context(CancelledContext(), str(root))

    with pytest.raises(RuntimeError):
        await restore_workspace_checkpoint(str(tmp_path / "dest"), b"")
    with pytest.raises(RuntimeError):
        await validate_workspace_checkpoint(b"")


def test_checkpoint_helpers(tmp_path: Path) -> None:
    assert checkpoint_excluded("a/node_modules/b")
    assert checkpoint_excluded("a/.agentflow/b")
    assert not checkpoint_excluded("node_modules-keep/x")
    assert checkpoint_restore_excluded(".agentflow/token")
    assert not checkpoint_restore_excluded("node_modules/huge")
    assert checkpoint_path("dir/../file.txt") == "file.txt"
    for bad in ("", ".", "..", "../escape", "/abs/path"):
        with pytest.raises(ValueError, match="invalid checkpoint path"):
            checkpoint_path(bad)
    assert len(empty_workspace_checkpoint()) > 0
    assert not workspace_dir_has_content(str(tmp_path / "missing"))
    only_runtime = tmp_path / "only-runtime"
    (only_runtime / ".agentflow").mkdir(parents=True)
    assert not workspace_dir_has_content(str(only_runtime))
    (only_runtime / "file.txt").write_text("x")
    assert workspace_dir_has_content(str(only_runtime))
    real_file = tmp_path / "file"
    real_file.write_text("x")
    with pytest.raises(RuntimeError, match="not a directory"):
        workspace_dir_has_content(str(real_file))


def test_replace_restored_workspace_rolls_back_on_concurrent_write(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / ".agentflow").mkdir(parents=True)
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "from-snapshot.txt").write_text("snap")

    def hook() -> None:
        (root / "raced.txt").write_text("concurrent")

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        replace_restored_workspace_with_race_hook(str(stage), str(root), hook)
    assert (root / "raced.txt").read_text() == "concurrent"
    assert not (root / "from-snapshot.txt").exists()
    assert (stage / "from-snapshot.txt").read_text() == "snap"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["stage", "ws"]