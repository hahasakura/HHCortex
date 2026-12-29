"""Preview archive, tar-zstd and CAS tests."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import shutil

import pytest
from test_preview_support import PreviewRepoFacade, archive_of, write_fixture

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.preview import (
    Config,
    DBStore,
    ErrLimitExceeded,
    ErrMissingIndex,
    ErrPreviewBusy,
    ErrPreviewGone,
    ErrUnsafePath,
    ErrUnsupportedEntry,
    FileEntry,
    Limits,
    Service,
    archive_dir,
    extract_tar_zst,
    inspect_tar_zst,
    parse_preview_path,
    read_tar_zst_member,
    sanitize_rel_path,
    uses_history_api,
)
from hhcortex.preview import (
    archive as archive_mod,
)
from hhcortex.preview import (
    gateway as gateway_mod,
)

write_tar_zst = archive_mod.write_tar_zst

LIMITS = Limits(max_files=20, max_compressed=1 << 20, max_expanded=1 << 20)


def _remove_tree(path: str) -> None:
    def onerror(func, target, _exc):
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        func(target)

    shutil.rmtree(path, onerror=onerror)


def test_sanitize_rel_path_rejects_traversal() -> None:
    for raw in ("", "/abs", "..", "foo/../bar", "foo\\bar", "foo/%2e%2e/bar", "foo\x00bar"):
        with pytest.raises(ErrUnsafePath):
            sanitize_rel_path(raw)
    assert sanitize_rel_path("frontend/dist") == "frontend/dist"


def test_archive_dir_rejects_symlink_and_missing_index(tmp_path) -> None:
    workspace = str(tmp_path / "ws")
    dist = os.path.join(workspace, "dist")
    os.makedirs(dist, exist_ok=True)
    write_fixture(workspace, "dist/readme.txt", "no index")
    limits = Limits(max_files=10, max_compressed=1 << 20, max_expanded=1 << 20)
    with pytest.raises(ErrMissingIndex):
        archive_dir(workspace, "dist", "index.html", limits, io.BytesIO())

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside = outside_dir / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    write_fixture(workspace, "dist/index.html", "<html></html>")
    link = os.path.join(dist, "link.js")
    try:
        os.symlink(str(outside), link)
    except OSError as exc:  # pragma: no cover - platform dependent
        pytest.skip(f"cannot create symlink: {exc}")
    try:
        with pytest.raises(ErrUnsupportedEntry):
            archive_dir(workspace, "dist", "index.html", limits, io.BytesIO())

        other_workspace = str(tmp_path / "other")
        write_fixture(other_workspace, "build/index.html", "<html>outside</html>")
        dir_link = os.path.join(workspace, "linked")
        try:
            os.symlink(other_workspace, dir_link, target_is_directory=True)
        except OSError as exc:  # pragma: no cover - platform dependent
            pytest.skip(f"cannot create directory symlink: {exc}")
        with pytest.raises(ErrUnsupportedEntry):
            archive_dir(workspace, "linked/build", "index.html", Limits(), io.BytesIO())
    finally:
        # Remove symlinks before temporary directory cleanup.
        for candidate in (link, os.path.join(workspace, "linked")):
            try:
                if os.path.islink(candidate):
                    os.unlink(candidate)
            except OSError:
                pass


def test_archive_dir_is_deterministic_and_round_trips(tmp_path) -> None:
    workspace = str(tmp_path / "ws")
    write_fixture(workspace, "dist/index.html", "<html><script src=/assets/app.js></script></html>")
    write_fixture(workspace, "dist/assets/app.js", "console.log('ok')")
    limits = Limits(max_files=20, max_compressed=1 << 20, max_expanded=1 << 20)
    first = io.BytesIO()
    second = io.BytesIO()
    a = archive_dir(workspace, "dist", "index.html", limits, first)
    b = archive_dir(workspace, "dist", "index.html", limits, second)
    assert a.sha256
    assert a.sha256 == b.sha256
    assert first.tell() == second.tell()

    inspected = inspect_tar_zst(io.BytesIO(first.getvalue()), "index.html", limits)
    assert inspected.file_count == 2
    assert inspected.sha256 == a.sha256

    dest = str(tmp_path / "expanded")
    extract_tar_zst(io.BytesIO(first.getvalue()), dest, limits)
    with open(os.path.join(dest, "index.html"), "rb") as handle:
        body = handle.read()
    assert b"/assets/app.js" in body
    member = read_tar_zst_member(io.BytesIO(first.getvalue()), "assets/app.js", limits)
    assert b"console.log" in member


def test_uses_history_api_finds_client_routers() -> None:
    cases = [
        (
            "router in a vendor chunk",
            {
                "index.html": '<script type="module" src="/assets/app.js"></script>',
                "assets/app.js": 'import"./vendor.js"',
                "assets/vendor.js": 'history.replaceState(s,"",u)',
            },
            True,
        ),
        (
            "inline script",
            {"index.html": '<script>history.pushState(null,"","/x")</script>'},
            True,
        ),
        (
            "static page",
            {"index.html": "<p>hi</p>", "assets/app.js": "console.log(1)", "notes.md": "pushState"},
            False,
        ),
    ]
    for _name, files, want in cases:
        body = archive_of(LIMITS, files)
        assert uses_history_api(io.BytesIO(body), LIMITS) is want


class _OneByteReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._index = 0

    def read(self, _size: int = -1) -> bytes:
        if self._index >= len(self._data):
            return b""
        byte = self._data[self._index : self._index + 1]
        self._index += 1
        return byte


def test_contains_any_spans_reads() -> None:
    body = "x" * ((64 << 10) - 4) + "pushState" + "y" * 10
    for reader in (io.BytesIO(body.encode()), _OneByteReader(body.encode())):
        assert archive_mod.contains_any(reader, archive_mod.history_calls) is True
    assert archive_mod.contains_any(io.BytesIO(("pushStat" * 20000).encode()), archive_mod.history_calls) is False


async def test_db_store_round_trip() -> None:
    st = await repo.open_test()
    try:
        facade = PreviewRepoFacade(st)
        store = DBStore(facade)
        payload = b"hello-preview"
        digest = hashlib.sha256(payload).hexdigest()
        await store.put(digest, io.BytesIO(payload), len(payload), digest)
        obj, meta = await store.open(digest)
        try:
            assert meta.size == len(payload)
            assert obj.read() == payload
        finally:
            obj.close()
    finally:
        await st.close()


def test_parse_preview_path() -> None:
    token = "ab" * 16
    got_token, rel, ok = parse_preview_path("/preview/" + token + "/assets/app.js")
    assert ok is True
    assert got_token == token
    assert rel == "assets/app.js"
    assert parse_preview_path("/api/runs/x/preview")[2] is False
    rewritten = gateway_mod.rewrite_root_relative_refs(
        '<script src="/assets/app.js"></script>', "/preview/" + token
    )
    assert ("/preview/" + token + "/assets/app.js") in rewritten


def test_rewrite_js_root_urls_prefixes_quoted_assets() -> None:
    prefix = "/preview/" + "ab" * 16
    src = (
        'import("/assets/chunk.js");const a="/static/logo.svg";'
        "const b='/api/runs';const c=\"./assets/ok.js\""
    )
    got = gateway_mod.rewrite_js_root_urls(src, prefix)
    assert ('import("' + prefix + '/assets/chunk.js")') in got
    assert ('"' + prefix + '/static/logo.svg"') in got
    assert "'/api/runs'" in got
    assert '"./assets/ok.js"' in got
    again = gateway_mod.rewrite_js_root_urls(got, prefix)
    assert (prefix + prefix) not in again


def test_rewrite_preview_html_fills_viewport() -> None:
    got = gateway_mod.rewrite_preview_html(
        b"<html><head></head><body>hi</body></html>", "/preview/tok", "", True
    ).decode()
    assert "data-af-preview-viewport" in got
    assert "min-height:100%" in got
    again = gateway_mod.rewrite_preview_html(got.encode(), "/preview/tok", "", True).decode()
    assert again.count("data-af-preview-viewport") == 1


def test_rewrite_preview_html_injects_backend() -> None:
    got = gateway_mod.rewrite_preview_html(
        b"<html><head></head><body>hi</body></html>",
        "/preview/tok",
        "https://api.example.com/v1",
        True,
    ).decode()
    assert "data-af-preview-backend" in got
    assert 'window.__AGENTFLOW_PREVIEW_BACKEND__="https://api.example.com/v1"' in got
    assert "window.fetch = function" in got
    assert "XMLHttpRequest.prototype.open" in got
    assert "navigator.sendBeacon" in got
    assert 'var prefix = "/preview/tok";' in got
    idx = got.find("data-af-preview-backend")
    assert idx >= 0 and "function retarget" in got[idx:]
    again = gateway_mod.rewrite_preview_html(
        got.encode(), "/preview/tok", "https://evil.example", True
    ).decode()
    assert again.count("data-af-preview-backend") == 1
    plain = gateway_mod.rewrite_preview_html(
        b"<html><head></head><body>hi</body></html>", "/preview/tok", "", True
    ).decode()
    assert "__AGENTFLOW_PREVIEW_BACKEND__" not in plain


# --- Tar-zstd archive ---


def _tar_zst_test_entries(tmp_path) -> list[FileEntry]:
    entries: list[FileEntry] = []
    for name in ("index.html", "app.js"):
        abs_path = str(tmp_path / name)
        body = ("content of " + name).encode()
        with open(abs_path, "wb") as handle:
            handle.write(body)
        entries.append(FileEntry(abs=abs_path, name=name, mode=0o644, size=len(body)))
    return entries


def test_write_tar_zst_reports_hash_and_size_of_written_bytes(tmp_path) -> None:
    entries = _tar_zst_test_entries(tmp_path)
    buf = io.BytesIO()
    digest, n = write_tar_zst(buf, entries, 0)
    want = hashlib.sha256(buf.getvalue()).hexdigest()
    assert digest == want
    assert n == len(buf.getvalue()) and n != 0
    res = inspect_tar_zst(
        io.BytesIO(buf.getvalue()),
        "index.html",
        Limits(max_files=10, max_compressed=1 << 20, max_expanded=1 << 20),
    )
    assert res.sha256 == digest
    assert res.compressed_size == n
    assert res.file_count == len(entries)


def test_write_tar_zst_enforces_compressed_limit(tmp_path) -> None:
    with pytest.raises(ErrLimitExceeded):
        write_tar_zst(io.BytesIO(), _tar_zst_test_entries(tmp_path), 8)


def test_write_tar_zst_propagates_missing_source_file(tmp_path) -> None:
    entries = [
        FileEntry(
            abs=str(tmp_path / "gone.html"),
            name="gone.html",
            mode=0o644,
            size=1,
        )
    ]
    with pytest.raises(OSError):
        write_tar_zst(io.BytesIO(), entries, 0)


def test_inspect_tar_zst_enforces_expanded_limit(tmp_path) -> None:
    entries = _tar_zst_test_entries(tmp_path)
    total = sum(entry.size for entry in entries)
    buf = io.BytesIO()
    write_tar_zst(buf, entries, 0)
    limits = Limits(max_files=10, max_compressed=1 << 20, max_expanded=total)
    inspect_tar_zst(io.BytesIO(buf.getvalue()), "index.html", limits)
    limits = Limits(max_files=10, max_compressed=1 << 20, max_expanded=total - 1)
    with pytest.raises(ErrLimitExceeded) as info:
        inspect_tar_zst(io.BytesIO(buf.getvalue()), "index.html", limits)
    assert "expanded size" in str(info.value)


# --- CAS archive ---


def _archive_config() -> Config:
    return Config(
        public_scheme="http",
        finalization_timeout=60.0,
        default_retention=3600.0,
        max_files=20,
        max_compressed=1 << 20,
        max_expanded=1 << 20,
    )


async def test_fail_does_not_overwrite_ready_preview() -> None:
    st = await repo.open_test()
    try:
        facade = PreviewRepoFacade(st)
        svc = Service(facade, DBStore(facade), _archive_config())
        now = svc.clock().replace(tzinfo=None)
        preview = models.RunPreview(
            id="preview-ready-cas",
            run_id="run-ready-cas",
            kind=constants.PreviewKindStatic,
            status=constants.PreviewReady,
            source_path="dist",
            entry_file="index.html",
            storage_key="abc",
            created_at=now,
            updated_at=now,
        )
        await st.previews.put_preview(preview)
        await svc.fail(preview, RuntimeError("stale archiver"))
        got = await st.previews.preview(preview.id)
        assert got is not None and got.status == constants.PreviewReady
    finally:
        await st.close()


async def test_concurrent_archive_local_keeps_ready(tmp_path) -> None:
    st = await repo.open_test()
    workspace = str(tmp_path / "ws")
    try:
        facade = PreviewRepoFacade(st)
        svc = Service(facade, DBStore(facade), _archive_config())
        os.makedirs(os.path.join(workspace, "dist"), exist_ok=True)
        write_fixture(workspace, "dist/index.html", "<html>ok</html>")
        run = models.Run(
            id="run-archive-cas",
            status="succeeded",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(enabled=True, kind="static", source_path="dist")
            ),
        )
        await st.runs.put_run(run)
        now = svc.clock().replace(tzinfo=None)
        preview = models.RunPreview(
            id="preview-" + run.id,
            run_id=run.id,
            kind=constants.PreviewKindStatic,
            status=constants.PreviewPending,
            source_path="dist",
            entry_file="index.html",
            created_at=now,
            updated_at=now,
        )
        await st.previews.put_preview(preview)

        errors: list[BaseException] = []

        async def archive() -> None:
            try:
                await svc.archive_local(run, preview, workspace)
            except BaseException as exc:
                await svc.fail(preview, exc)
                errors.append(exc)

        await asyncio.gather(archive(), archive())
        got = await st.previews.preview_by_run(run.id)
        assert got is not None and got.status == constants.PreviewReady
        for err in errors:
            assert isinstance(err, (ErrPreviewBusy, ErrPreviewGone))
    finally:
        await st.close()
        _remove_tree(workspace)