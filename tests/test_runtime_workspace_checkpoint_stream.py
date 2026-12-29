"""Workspace checkpoint streaming, transfer, legacy restore, temp cleanup, and Unix cases.

The Unix-only restricted-directory mode and FIFO git-index tests are skipped
on win32; the temporary-file cleanup test closes its probe handle before
unlinking because Windows cannot delete a file while a Python handle is open.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import pytest

from hhcortex.domain.constants import (
    RunnerWorkspaceOperationCheckpointAppend,
    RunnerWorkspaceOperationCheckpointCommit,
    RunnerWorkspaceOperationCheckpointExport,
    RunnerWorkspaceOperationCheckpointRead,
    RunnerWorkspaceOperationCheckpointUpload,
)
from hhcortex.domain.models import (
    RunnerWorkspaceRequest,
    WorkspaceCheckpointTransfer,
)
from hhcortex.runtime import workspace_checkpoint as wc
from hhcortex.runtime.workspace_checkpoint_transfer import (
    CheckpointTransfers,
    checkpoint_temp_base,
    remove_checkpoint_file,
)

NO_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX-only checkpoint behavior")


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


def _make_checkpoint(entries: list[tuple[str, str, int, bytes | str]]) -> bytes:
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as zipped, tarfile.open(
        fileobj=zipped, mode="w|", format=tarfile.PAX_FORMAT
    ) as writer:
        for name, kind, mode, extra in entries:
            header = tarfile.TarInfo(name)
            header.mode = mode
            if kind == "file":
                payload = extra if isinstance(extra, bytes) else extra.encode("utf-8")
                header.type = tarfile.REGTYPE
                header.size = len(payload)
                writer.addfile(header, io.BytesIO(payload))
            elif kind == "dir":
                header.type = tarfile.DIRTYPE
                writer.addfile(header)
            else:
                raise ValueError(kind)
    return out.getvalue()


@NO_GIT
@pytest.mark.asyncio
async def test_workspace_checkpoint_stream_preserves_git_and_large_artifacts(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    repository = root / "repo"
    repository.mkdir(parents=True)

    def write(rel: str, content: bytes) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    _run_git(repository, "init", "-q", "-b", "feature/unpushed")
    write("repo/source.txt", b"initial\n")
    write("repo/deleted.txt", b"tracked\n")
    write("repo/binary.dat", os.urandom(13 << 20))
    _run_git(repository, "add", ".")
    _run_git(repository, "commit", "-qm", "baseline")
    write("repo/source.txt", b"local commit\n")
    _run_git(repository, "commit", "-qam", "unpushed commit")
    write("repo/source.txt", b"staged change\n")
    _run_git(repository, "add", "source.txt")
    write("repo/source.txt", b"unstaged change\n")
    (repository / "deleted.txt").unlink()
    write("repo/.gitignore", b"ignored-report.txt\n")
    write("repo/ignored-report.txt", b"ignored but must survive\n")
    write("repo/vendor/local-patch.php", b"preserve dependency edits\n")
    write("repo/.zvec-grep/index", b"rebuildable cache\n")
    write(".agentflow/auth/token", b"excluded\n")
    with (root / "large-report.bin").open("wb") as report:
        report.truncate(270 << 20)

    head = _run_git(repository, "rev-parse", "HEAD")
    staged = _run_git(repository, "diff", "--cached", "--binary")
    unstaged = _run_git(repository, "diff", "--binary")

    archive_path = tmp_path / "archive"
    with archive_path.open("wb") as archive_file:
        await wc.create_workspace_checkpoint_to(str(root), archive_file)
    assert archive_path.stat().st_size > wc.WORKSPACE_CHECKPOINT_MAX_BYTES

    destination = tmp_path / "restored"
    with archive_path.open("rb") as archive_file:
        await wc.restore_workspace_checkpoint_from(str(destination), archive_file)

    restored_repo = destination / "repo"
    assert _run_git(restored_repo, "rev-parse", "HEAD") == head
    assert _run_git(restored_repo, "branch", "--show-current") == "feature/unpushed\n"
    assert _run_git(restored_repo, "diff", "--cached", "--binary") == staged
    assert _run_git(restored_repo, "diff", "--binary") == unstaged
    _run_git(restored_repo, "fsck", "--full")

    for rel in ("repo/ignored-report.txt", "repo/vendor/local-patch.php"):
        assert (destination / rel).read_bytes() == (root / rel).read_bytes(), rel
    assert (destination / "large-report.bin").stat().st_size == 270 << 20
    assert not os.path.lexists(destination / ".agentflow")
    assert not os.path.lexists(destination / "repo" / ".zvec-grep")
    assert (restored_repo / "binary.dat").read_bytes() == (
        repository / "binary.dat"
    ).read_bytes()


async def _transfer_call(
    pool: CheckpointTransfers,
    run_id: str,
    root: Path,
    operation: str,
    info: WorkspaceCheckpointTransfer | None = None,
) -> tuple[WorkspaceCheckpointTransfer, object]:
    response = await pool.handle(
        None,
        str(root),
        RunnerWorkspaceRequest(
            run_id=run_id,
            operation=operation,
            checkpoint_transfer=info,
        ),
    )
    result = WorkspaceCheckpointTransfer()
    if not response.error:
        payload = response.payload
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8")
        assert isinstance(payload, str), type(payload)
        result = WorkspaceCheckpointTransfer.from_wire(json.loads(payload))
    return result, response


@pytest.mark.asyncio
async def test_workspace_checkpoint_transfers_bound_scope_integrity_and_expiry(
    tmp_path: Path,
) -> None:
    pool = CheckpointTransfers()
    try:
        root = tmp_path / "root"
        root.mkdir()
        data = os.urandom(wc.WORKSPACE_CHECKPOINT_CHUNK_BYTES + 1)
        (root / "binary").write_bytes(data)

        export, response = await _transfer_call(
            pool, "run", root, RunnerWorkspaceOperationCheckpointExport
        )
        assert response.error == ""

        _, response = await _transfer_call(
            pool,
            "different-run",
            root,
            RunnerWorkspaceOperationCheckpointRead,
            WorkspaceCheckpointTransfer(id=export.id),
        )
        assert response.error != ""

        archive = bytearray()
        offset = 0
        while offset < export.size:
            chunk, response = await _transfer_call(
                pool,
                "run",
                root,
                RunnerWorkspaceOperationCheckpointRead,
                WorkspaceCheckpointTransfer(id=export.id, offset=offset),
            )
            assert response.error == ""
            assert chunk.data is not None
            assert len(chunk.data) <= wc.WORKSPACE_CHECKPOINT_CHUNK_BYTES
            archive.extend(chunk.data)
            offset += len(chunk.data)
        assert hashlib.sha256(archive).hexdigest() == export.sha256

        destination = tmp_path / "restored"
        upload, response = await _transfer_call(
            pool,
            "run",
            destination,
            RunnerWorkspaceOperationCheckpointUpload,
            WorkspaceCheckpointTransfer(size=export.size, sha256=export.sha256),
        )
        assert response.error == ""

        _, response = await _transfer_call(
            pool,
            "run",
            destination,
            RunnerWorkspaceOperationCheckpointAppend,
            WorkspaceCheckpointTransfer(id=upload.id, offset=1, data=b"x"),
        )
        assert response.error != ""

        _, response = await _transfer_call(
            pool,
            "run",
            destination,
            RunnerWorkspaceOperationCheckpointCommit,
            WorkspaceCheckpointTransfer(id=upload.id),
        )
        assert response.error != ""

        content = bytearray(archive)
        content[0] ^= 1
        offset = 0
        while offset < len(content):
            end = min(offset + wc.WORKSPACE_CHECKPOINT_CHUNK_BYTES, len(content))
            _, response = await _transfer_call(
                pool,
                "run",
                destination,
                RunnerWorkspaceOperationCheckpointAppend,
                WorkspaceCheckpointTransfer(
                    id=upload.id,
                    offset=offset,
                    data=bytes(content[offset:end]),
                ),
            )
            assert response.error == ""
            offset = end

        _, response = await _transfer_call(
            pool,
            "run",
            destination,
            RunnerWorkspaceOperationCheckpointCommit,
            WorkspaceCheckpointTransfer(id=upload.id),
        )
        assert response.error != ""
        assert not destination.exists()

        name = pool.items[export.id].file.name
        pool.sweep(time.monotonic() + 6 * 60)
        assert not os.path.exists(name)
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_workspace_checkpoint_legacy_index_cache_remains_restorable(
    tmp_path: Path,
) -> None:
    content = _make_checkpoint(
        [
            (".zvec-grep", "dir", 0o755, b""),
            (".zvec-grep/index", "file", 0o644, b""),
        ]
    )
    destination = tmp_path / "legacy"
    await wc.restore_workspace_checkpoint(str(destination), content)
    assert (destination / ".zvec-grep" / "index").exists()


def test_remove_checkpoint_file_stays_in_temp_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for base in (
        "..",
        "../etc/passwd",
        "agentflow-checkpoint-../x",
        "agentflow-checkpoint-",
        "agentflow-checkpoint-foo/bar",
        "passwd",
    ):
        assert not checkpoint_temp_base(base), base
    assert checkpoint_temp_base("agentflow-checkpoint-abc123")

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    outside = tmp_path / "outside"
    outside.mkdir()
    base = "agentflow-checkpoint-outside"
    outside_path = outside / base
    outside_path.write_bytes(b"")
    with outside_path.open("rb") as opened:
        pass
    remove_checkpoint_file(opened)
    assert outside_path.exists()

    name = tmp_path / "agentflow-checkpoint-abc123"
    name.write_bytes(b"")
    with name.open("rb") as opened:
        pass
    assert checkpoint_temp_base(name.name)
    remove_checkpoint_file(opened)
    assert not name.exists()


@POSIX
@pytest.mark.asyncio
async def test_workspace_checkpoint_restores_restricted_directory_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = tmp_path / "original"
    parent = original / "module-cache"
    nested = parent / "version"
    nested.mkdir(parents=True)
    go_mod = nested / "go.mod"
    go_mod.write_bytes(b"module example.org/fixture\n")
    os.chmod(go_mod, 0o444)
    os.chmod(nested, 0o500)
    os.chmod(parent, 0o555)
    restored_parent = tmp_path / "restored" / "module-cache"
    restored_nested = restored_parent / "version"
    try:
        archive = await wc.create_workspace_checkpoint(str(original))
        validation_temp = tmp_path / "validation"
        validation_temp.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(validation_temp))
        await wc.validate_workspace_checkpoint(archive)
        assert list(validation_temp.iterdir()) == []

        destination = tmp_path / "restored"
        await wc.restore_workspace_checkpoint(str(destination), archive)
        assert stat.S_IMODE(os.stat(restored_parent).st_mode) == 0o555
        assert stat.S_IMODE(os.stat(restored_nested).st_mode) == 0o500
        restored_file = restored_nested / "go.mod"
        assert stat.S_IMODE(os.stat(restored_file).st_mode) == 0o444
        assert restored_file.read_bytes() == b"module example.org/fixture\n"
    finally:
        for directory in (restored_nested, restored_parent, nested, parent):
            if directory.exists():
                os.chmod(directory, 0o700)
        if go_mod.exists():
            os.chmod(go_mod, 0o600)


@POSIX
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo unavailable")
@pytest.mark.asyncio
async def test_create_workspace_checkpoint_rejects_git_index_fifo_immediately(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    repo = root / "repo"
    (repo / ".cache").mkdir(parents=True)
    (repo / ".cache" / "x").write_bytes(b"cache")
    (repo / ".git").mkdir()
    (repo / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
    os.mkfifo(repo / ".git" / "index", 0o600)

    started = time.monotonic()
    with pytest.raises(RuntimeError, match="unsupported checkpoint file"):
        await asyncio.wait_for(
            wc.create_workspace_checkpoint_context(None, str(root)),
            timeout=2.0,
        )
    assert time.monotonic() - started < 2.0
