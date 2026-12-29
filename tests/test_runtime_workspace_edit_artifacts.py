"""Workspace edit, artifact restore and request slot tests."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest

from hhcortex.domain.models import WorkspaceArtifactFile
from hhcortex.runtime.workspace_artifacts import (
    archived_artifact_path,
    restore_missing_workspace_artifacts,
    snapshot_artifact_outputs,
    write_artifact_input,
)
from hhcortex.runtime.workspace_edit import (
    create_workspace_file,
    replace_workspace_file,
    resolve_workspace_edit_path,
    workspace_content_sha,
    write_workspace_file,
)
from hhcortex.runtime.workspace_request_slots import (
    WORKSPACE_REQUEST_CONCURRENCY,
    WorkspaceRequestSlots,
)


def _symlink(target: str, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def test_workspace_edit_rejects_stale_and_escaping_writes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "main.txt"
    target.write_text("old")
    sha = write_workspace_file(str(root), "main.txt", "new", workspace_content_sha("old"))
    assert sha == workspace_content_sha("new")
    assert target.read_text() == "new"
    with pytest.raises(RuntimeError):
        write_workspace_file(str(root), "main.txt", "stale", workspace_content_sha("old"))

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    _symlink(str(outside), root / "link")
    (root / ".env").write_text("secret")
    for path in ("../secret", "/etc/passwd", "link/secret", ".env"):
        with pytest.raises((RuntimeError, ValueError)):
            write_workspace_file(str(root), path, "overwrite", workspace_content_sha("secret"))
    assert (outside / "secret").read_text() == "secret"
    assert (root / ".env").read_text() == "secret"


def test_workspace_edit_create_requires_missing_version(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    sha = write_workspace_file(str(root), "new.txt", "new", "missing")
    assert sha == workspace_content_sha("new")
    assert (root / "new.txt").read_text() == "new"
    with pytest.raises(RuntimeError):
        write_workspace_file(str(root), "new.txt", "overwrite", "missing")
    assert (root / "new.txt").read_text() == "new"
    with pytest.raises(RuntimeError, match='"missing"'):
        write_workspace_file(str(root), "absent.txt", "new", "")
    with pytest.raises(RuntimeError, match="mkdir -p"):
        write_workspace_file(str(root), "absent/new.txt", "new", "missing")
    _symlink(str(tmp_path), root / "symlink-dir")
    with pytest.raises((RuntimeError, ValueError)):
        write_workspace_file(str(root), "symlink-dir/escape.txt", "new", "missing")


def test_workspace_edit_rejects_invalid_text_and_binary(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ValueError):
        write_workspace_file(str(root), "a.txt", "bad\x00content", "missing")
    with pytest.raises(ValueError):
        write_workspace_file(str(root), "a.txt", "x" * ((1 << 20) + 1), "missing")
    binary = root / "bin.dat"
    binary.write_bytes(b"\x00\x01\x02")
    with pytest.raises(RuntimeError):
        write_workspace_file(str(root), "bin.dat", "text", workspace_content_sha_bytes(binary))


def workspace_content_sha_bytes(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_workspace_edit_preserves_original_file_mode(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "run.sh"
    target.write_bytes(b"echo old\n")
    if os.name == "posix":
        os.chmod(target, 0o751)
    write_workspace_file(str(root), "run.sh", "echo new\n", workspace_content_sha("echo old\n"))
    assert target.read_text() == "echo new\n"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o751
        os.chmod(target, 0o444)
        write_workspace_file(str(root), "run.sh", "echo third\n", workspace_content_sha("echo new\n"))
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o444


def test_resolve_workspace_edit_path_matrix(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.go").write_text("x")
    _symlink(str(tmp_path), root / "link")
    cases = [
        ("src/main.go", "sha", str(Path("src") / "main.go"), True),
        ("src/./main.go", "sha", str(Path("src") / "main.go"), True),
        ("src/new.go", "missing", str(Path("src") / "new.go"), True),
        ("src/new.go", "sha", "", False),
        ("absent/new.go", "missing", "", False),
        (".", "missing", "", False),
        ("..", "missing", "", False),
        ("../escape", "missing", "", False),
        ("/etc/passwd", "sha", "", False),
        (".env", "missing", "", False),
        ("src/.git/config", "missing", "", False),
        ("link", "sha", "", False),
        ("link/file", "missing", "", False),
    ]
    for path, expected, want, ok in cases:
        if ok:
            got = resolve_workspace_edit_path(str(root), path, expected)
            assert got == want, path
        else:
            with pytest.raises((RuntimeError, ValueError)):
                resolve_workspace_edit_path(str(root), path, expected)


def test_create_and_replace_workspace_file(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    create_workspace_file(str(root), "new.txt", "hello")
    assert (root / "new.txt").read_text() == "hello"
    with pytest.raises(FileExistsError):
        create_workspace_file(str(root), "new.txt", "overwrite")
    assert (root / "new.txt").read_text() == "hello"

    (root / "src").mkdir()
    target = root / "src" / "main.go"
    target.write_text("old")
    replace_workspace_file(str(root), str(root), str(Path("src") / "main.go"), "new", 0o640)
    assert target.read_text() == "new"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o640
    leftovers = list((root / "src").glob(".agentflow-edit-*"))
    assert leftovers == []
    with pytest.raises(FileNotFoundError):
        replace_workspace_file(
            str(root), str(root), str(Path("missing") / "x.go"), "x", 0o644
        )


def test_restore_missing_artifacts_preserves_existing_and_races(tmp_path: Path) -> None:
    import threading

    root = tmp_path / "root"
    root.mkdir()
    (root / "change-report.md").write_text("new group edits")
    files = [
        WorkspaceArtifactFile(
            path="docs/design.md",
            content="archived design",
            sha256=workspace_content_sha("archived design"),
        ),
        WorkspaceArtifactFile(
            path="change-report.md",
            content="old report",
            sha256=workspace_content_sha("old report"),
        ),
    ]
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            restore_missing_workspace_artifacts(str(root), files)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert (root / "docs" / "design.md").read_text() == "archived design"
    assert (root / "change-report.md").read_text() == "new group edits"
    again = restore_missing_workspace_artifacts(str(root), files)
    assert again is not None and len(again) == 0
    assert restore_missing_workspace_artifacts(str(root), []) is None


def test_restore_missing_artifacts_rejects_unsafe_and_corrupt(tmp_path: Path) -> None:
    for path in ("../escape", "/tmp/escape", ".git/config", "sub/.env"):
        with pytest.raises((ValueError, RuntimeError)):
            restore_missing_workspace_artifacts(
                str(tmp_path / "unsafe"),
                [WorkspaceArtifactFile(path=path, content="x", sha256=workspace_content_sha("x"))],
            )
    with pytest.raises(ValueError):
        archived_artifact_path("a/.hidden/file")
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ValueError):
        restore_missing_workspace_artifacts(
            str(root),
            [
                WorkspaceArtifactFile(
                    path="first.md", content="valid", sha256=workspace_content_sha("valid")
                ),
                WorkspaceArtifactFile(
                    path="bad.md", content="corrupted", sha256=workspace_content_sha("original")
                ),
            ],
        )
    assert not (root / "first.md").exists()

    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink(str(outside), root / "link")
    restore_missing_workspace_artifacts(
        str(root),
        [
            WorkspaceArtifactFile(
                path="link/report.md", content="x", sha256=workspace_content_sha("x")
            )
        ],
    )
    assert not (outside / "report.md").exists()


def test_artifact_input_write_and_remove(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ValueError):
        write_artifact_input(str(root), "outside.txt", "", value_source(b"x"))
    rel = ".agentflow/inputs/task/input.bin"
    write_artifact_input(str(root), rel, "", value_source(b"payload"))
    target = root / ".agentflow" / "inputs" / "task" / "input.bin"
    assert target.read_bytes() == b"payload"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o444
    from hhcortex.runtime.workspace_artifacts import remove_artifact_inputs

    remove_artifact_inputs(str(root), [rel])
    assert not target.exists()
    bad_root = tmp_path / "bad"
    bad_root.mkdir()
    with pytest.raises(ValueError):
        remove_artifact_inputs(str(bad_root), ["elsewhere.txt"])


class value_source:
    def __init__(self, body: bytes) -> None:
        self.buffer = __import__("io").BytesIO(body)

    def read(self, size: int = -1) -> bytes:
        return self.buffer.read(size)


def test_snapshot_artifact_outputs(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "out.txt").write_text("one")
    baseline = snapshot_artifact_outputs(str(root), ["out.txt", "missing.txt"])
    assert baseline is not None
    assert baseline.unchanged("out.txt", os.stat(root / "out.txt"))
    assert not baseline.unchanged("missing.txt", os.stat(root / "out.txt"))
    assert snapshot_artifact_outputs(str(root), []) is None
    with pytest.raises(ValueError):
        snapshot_artifact_outputs(str(root), ["../escape"])


@pytest.mark.asyncio
async def test_workspace_request_slots_allocate_eight_per_workspace() -> None:
    slots = WorkspaceRequestSlots()
    releases: list = []
    queued = []
    for workspace in range(10):
        key = str(workspace)
        for slot in range(WORKSPACE_REQUEST_CONCURRENCY):
            release = await slots.enqueue(key).wait()
            releases.append(release)
        ninth = slots.enqueue(key)
        assert not ninth.is_ready(), key
        queued.append(ninth)
    for release in releases:
        release()
    for slot in queued:
        release = await slot.wait()
        assert slot.is_ready()
        release()
    assert slots.queues == {}


@pytest.mark.asyncio
async def test_workspace_request_slots_handoff_order_and_canceled_waiter() -> None:
    slots = WorkspaceRequestSlots()
    held = [await slots.enqueue("work").wait() for _ in range(WORKSPACE_REQUEST_CONCURRENCY)]
    canceled = slots.enqueue("work")
    first = slots.enqueue("work")
    nxt = slots.enqueue("work")

    canceled_task = asyncio.create_task(canceled.wait())
    await asyncio.sleep(0)
    canceled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await canceled_task

    held[0]()
    assert first.is_ready()
    assert not nxt.is_ready()

    first_release = await first.wait()
    assert not nxt.is_ready()
    first_release()
    assert nxt.is_ready()
    next_release = await nxt.wait()
    next_release()
    for release in held[1:]:
        release()
    assert slots.queues == {}