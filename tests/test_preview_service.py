"""Preview service case tests."""

from __future__ import annotations

import dataclasses
import datetime as dt
import io
import os
import tarfile

import pytest
import zstandard
from test_preview_support import (
    CanceledContext,
    FakeRequest,
    PreviewHost,
    RaisingReader,
    preview_service,
    write_fixture,
)

from hhcortex.domain import constants, models
from hhcortex.domain.preview import DomainError, preview_id
from hhcortex.preview import (
    Config,
    DBStore,
    ErrLimitExceeded,
    ErrMissingIndex,
    ErrPreviewBusy,
    ErrPreviewExpired,
    ErrPreviewNotFound,
    ErrUnsupportedEntry,
    Limits,
    PreviewCanceledError,
    PreviewError,
    Service,
    archive_dir,
    extract_tar_zst,
    hash_token,
    inject_preview_backend,
    inject_preview_history,
    inject_preview_viewport,
    inspect_tar_zst,
    new_opaque_token,
    preview_entry_exists,
    read_tar_zst_member,
    rewrite_root_relative_refs,
    token_hash_equal,
    write_download_zip,
)
from hhcortex.preview import archive as archive_mod


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _tar_header(name: str, *, size: int = 0, mode: int = 0o644, kind: bytes = tarfile.REGTYPE) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.size = size
    return info


def _make_bundle(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for info, body in entries:
            if body is None:
                archive.addfile(info)
            else:
                archive.addfile(info, io.BytesIO(body))
    return zstandard.ZstdCompressor().compress(raw.getvalue())


async def test_preview_stray_navigation_and_inject_helpers() -> None:
    async with preview_service() as (svc, _st):
        token = "a" * 32
        cases = [
            (
                "navigate",
                "GET",
                "text/html",
                "navigate",
                "same-origin",
                "https://preview.example/preview/" + token + "/page",
                "preview.example",
                True,
            ),
            (
                "head fallback",
                "HEAD",
                "text/html",
                "",
                "",
                "https://preview.example/preview/" + token + "/",
                "preview.example",
                True,
            ),
            (
                "not navigation",
                "POST",
                "text/html",
                "",
                "",
                "https://preview.example/preview/" + token + "/",
                "preview.example",
                False,
            ),
            ("bad referrer", "GET", "text/html", "", "", ":", "preview.example", False),
            (
                "cross site",
                "GET",
                "text/html",
                "navigate",
                "cross-site",
                "https://preview.example/preview/" + token + "/",
                "preview.example",
                False,
            ),
            (
                "wrong host",
                "GET",
                "text/html",
                "",
                "",
                "https://other.example/preview/" + token + "/",
                "another.example",
                False,
            ),
            (
                "wrong path",
                "GET",
                "text/html",
                "",
                "",
                "https://preview.example/other",
                "preview.example",
                False,
            ),
        ]
        for name, method, accept, mode, site, referer, host, ok in cases:
            req = FakeRequest(
                method,
                "https://" + host + "/login?q=1",
                headers={
                    "Accept": accept,
                    "Sec-Fetch-Mode": mode,
                    "Sec-Fetch-Site": site,
                    "Referer": referer,
                },
                host=host,
                scope_path="/login",
            )
            target, got_ok = await svc.stray_navigation_target(req)
            assert got_ok == ok, name
            if ok:
                assert "/login?q=1" in target, name
    assert "data-af-preview-viewport" in inject_preview_viewport(
        "<html data-af-preview-viewport></html>"
    )
    assert inject_preview_viewport("<body>x</body>").startswith("<style")
    backend = inject_preview_backend(
        '<html><head lang="en"></head></html>', "/preview/x", "https://api.example"
    )
    assert "data-af-preview-backend" in backend
    assert inject_preview_backend("<body>x</body>", "/preview/x", "https://api.example").startswith(
        "<script"
    )
    assert inject_preview_history("<body>x</body>", "/preview/x", False).startswith("<script")
    assert "data-af-preview-history" in inject_preview_history(
        "<html data-af-preview-history></html>", "/preview/x", False
    )
    assert rewrite_root_relative_refs("unchanged", "") == "unchanged"


async def test_preview_accept_upload_branches(tmp_path) -> None:
    workspace = str(tmp_path / "workspace")
    os.makedirs(os.path.join(workspace, "dist"), exist_ok=True)
    write_fixture(workspace, "dist/index.html", "<html>upload</html>")
    async with preview_service() as (svc, st):
        buf = io.BytesIO()
        archive_dir(workspace, "dist", "index.html", svc.limits(), buf)
        archive = buf.getvalue()
        run = models.Run(
            id="run-upload",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(enabled=True, kind="static")
            ),
        )
        await st.runs.put_run(run)
        token = "upload-token"
        now = _now()
        preview = models.RunPreview(
            id="preview-upload",
            run_id=run.id,
            status=constants.PreviewArchiving,
            kind=constants.PreviewKindStatic,
            entry_file="index.html",
            owner_runner_id="runner",
            upload_token_hash=hash_token(token),
            upload_max_bytes=1 << 20,
            upload_expires_at=now + dt.timedelta(hours=1),
            created_at=now,
            updated_at=now,
        )
        await st.previews.put_preview(preview)
        await svc.accept_upload(preview.id, "runner", token, io.BytesIO(archive))
        got = await st.previews.preview(preview.id)
        assert got is not None and got.status == constants.PreviewReady
        with pytest.raises(PreviewError):
            await svc.accept_upload("missing", "runner", token, io.BytesIO(b""))
        mutations = [
            {"owner_runner_id": "other"},
            {"upload_token_hash": hash_token("other")},
            {"upload_expires_at": now - dt.timedelta(hours=1)},
            {"status": constants.PreviewFailed},
        ]
        for index, mutation in enumerate(mutations):
            pid = "invalid-" + chr(ord("a") + index)
            p = dataclasses.replace(preview, id=pid, run_id=pid, **mutation)
            await st.previews.put_preview(p)
            with pytest.raises(PreviewError):
                await svc.accept_upload(p.id, "runner", token, io.BytesIO(b""))
        limited = dataclasses.replace(
            preview,
            id="limited-upload",
            run_id="limited-upload",
            status=constants.PreviewPending,
            upload_max_bytes=1,
        )
        await st.previews.put_preview(limited)
        with pytest.raises(ErrLimitExceeded):
            await svc.accept_upload(limited.id, "runner", token, io.StringIO("too large"))


async def test_preview_host_finalization_branches() -> None:
    async with preview_service() as (svc, st):
        host = PreviewHost()
        host.facts_ok = True
        svc.set_host(host)
        invalid = models.Run(
            id="invalid-run",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(
                    enabled=True, kind="static", source_path="../bad"
                )
            ),
        )
        assert not await svc.begin_finalization(invalid)
        got = await st.previews.preview_by_run(invalid.id)
        assert got is not None and got.status == constants.PreviewFailed

        skipped = models.Run(
            id="skip-run",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(enabled=True, kind="static", source_path="dist")
            ),
        )
        await st.runs.put_run(skipped)
        assert not await svc.begin_finalization(skipped)
        got = await st.previews.preview_by_run(skipped.id)
        assert got is not None and got.status == constants.PreviewSkipped

        runner = models.Run(
            id="runner-build",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(enabled=True, kind="static", source_path="dist")
            ),
            execution_context=models.TelemetryContext(
                execution_mode=constants.ExecutionModeRunner, execution_runner_id="runner-1"
            ),
        )
        await st.runs.put_run(runner)
        assert await svc.archive_built_preview(runner)
        assert len(host.queued) == 1 and host.queued[0].upload_token != ""
        pending = await st.previews.preview_by_run(runner.id)
        assert pending is not None
        await svc.on_archive_task_completed(
            models.RunnerTask(
                run_id=runner.id,
                action=constants.RunnerTaskActionArchivePreview,
                status="failed",
                error="archive failed",
            )
        )
        got = await st.previews.preview(pending.id)
        assert got is not None and got.status == constants.PreviewFailed
        await svc.on_archive_task_completed(models.RunnerTask(action="other"))


async def test_preview_build_replacement() -> None:
    async with preview_service() as (svc, st):
        host = PreviewHost()
        svc.set_host(host)
        run = models.Run(
            id="cvs-replace",
            execution_context=models.TelemetryContext(
                execution_mode=constants.ExecutionModeRunner, execution_runner_id="runner"
            ),
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(
                    enabled=True, kind="static", source_path="dist", index_file="index.html"
                )
            ),
        )
        await st.runs.put_run(run)
        old = _now() - dt.timedelta(hours=1)
        existing = models.RunPreview(
            id=preview_id(run.id),
            run_id=run.id,
            status=constants.PreviewReady,
            kind=constants.PreviewKindStatic,
            storage_key="old-key",
            content_sha256="old",
            compressed_size=9,
            expanded_size=10,
            file_count=2,
            upload_token_hash="old-token",
            created_at=old,
            updated_at=old,
        )
        await st.previews.put_preview(existing)
        assert not await svc.begin_finalization(run)
        assert await svc.archive_built_preview(run)
        got = await st.previews.preview(existing.id)
        assert got is not None
        assert got.status == constants.PreviewArchiving
        assert got.storage_key == "" and got.content_sha256 == ""
        assert got.compressed_size == 0 and got.file_count == 0
        assert got.upload_token_hash != "" and len(host.queued) == 1
        skipped_run = dataclasses.replace(run, id="cvs-replace-skipped")
        await st.runs.put_run(skipped_run)
        skipped = dataclasses.replace(
            existing,
            id=preview_id(skipped_run.id),
            run_id=skipped_run.id,
            status=constants.PreviewSkipped,
            storage_key="",
        )
        await st.previews.put_preview(skipped)
        assert not await svc.begin_finalization(skipped_run)
        assert await svc.archive_built_preview(skipped_run)


async def test_preview_frontend_detection_branches(tmp_path) -> None:
    workspace = str(tmp_path / "workspace")
    os.makedirs(workspace, exist_ok=True)
    async with preview_service() as (svc, st):
        run = models.Run(
            id="detect",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(
                    enabled=True, source_path="dist", index_file="index.html"
                )
            ),
        )
        assert not svc.should_skip_non_frontend(run, "")
        assert svc.should_skip_non_frontend(run, workspace)
        os.makedirs(os.path.join(workspace, "dist"), exist_ok=True)
        write_fixture(workspace, "dist/index.html", "ok")
        assert not svc.should_skip_non_frontend(run, workspace)
        assert preview_entry_exists(workspace, run.workflow_snapshot.preview)
        assert not preview_entry_exists("", run.workflow_snapshot.preview)
        assert not preview_entry_exists(workspace, None)
        host = PreviewHost()
        svc.set_host(host)
        empty = str(tmp_path / "empty")
        os.makedirs(empty, exist_ok=True)
        assert await svc.skip_if_non_frontend(run, empty, ErrMissingIndex())
        assert len(host.released) == 1
        assert not await svc.skip_if_non_frontend(run, workspace, RuntimeError("other"))
        got = await st.previews.preview_by_run(run.id)
        assert got is not None


async def test_preview_reconcile_timeout_and_runner_branches() -> None:
    async with preview_service() as (svc, st):
        now = _now()
        svc.now = lambda: now
        missing = models.RunPreview(
            id="reconcile-missing", run_id="missing-run", status=constants.PreviewPending, created_at=now
        )
        await st.previews.put_preview(missing)
        await svc.reconcile_one(missing, now)
        got = await st.previews.preview(missing.id)
        assert got is not None and got.status == constants.PreviewFailed

        run = models.Run(
            id="reconcile-run",
            execution_context=models.TelemetryContext(execution_mode=constants.ExecutionModeRunner),
        )
        await st.runs.put_run(run)
        timed_out = models.RunPreview(
            id="reconcile-timeout",
            run_id=run.id,
            status=constants.PreviewPending,
            created_at=now - dt.timedelta(hours=2),
        )
        await st.previews.put_preview(timed_out)
        await svc.reconcile_one(timed_out, now)
        got = await st.previews.preview(timed_out.id)
        assert got is not None and got.status == constants.PreviewFailed

        runner_run = models.Run(
            id="reconcile-runner",
            execution_context=models.TelemetryContext(execution_mode=constants.ExecutionModeRunner),
        )
        await st.runs.put_run(runner_run)
        runner_preview = models.RunPreview(
            id="reconcile-runner-preview",
            run_id=runner_run.id,
            status=constants.PreviewArchiving,
            owner_runner_id="runner",
            created_at=now,
        )
        await st.previews.put_preview(runner_preview)
        await svc.reconcile_one(runner_preview, now)
        got = await st.previews.preview(runner_preview.id)
        assert got is not None and got.status == constants.PreviewArchiving

        local_run = models.Run(id="reconcile-local")
        await st.runs.put_run(local_run)
        local_preview = models.RunPreview(
            id="reconcile-local-preview",
            run_id=local_run.id,
            status=constants.PreviewPending,
            created_at=now,
            source_path="dist",
            entry_file="index.html",
        )
        await st.previews.put_preview(local_preview)
        await svc.reconcile_one(local_preview, now)
        got = await st.previews.preview(local_preview.id)
        assert got is not None and got.status == constants.PreviewPending

        bad_host = PreviewHost()
        svc.set_host(bad_host)
        await svc.reconcile_one(local_preview, now)
        got = await st.previews.preview(local_preview.id)
        assert got is not None and got.status == constants.PreviewFailed

        ready = dataclasses.replace(
            runner_preview,
            id="task-ready",
            run_id="task-ready-run",
            status=constants.PreviewReady,
            storage_key="blob",
        )
        await st.runs.put_run(models.Run(id=ready.run_id))
        await st.previews.put_preview(ready)
        host = PreviewHost()
        svc.set_host(host)
        await svc.on_archive_task_completed(models.RunnerTask(run_id="missing", action="other"))
        await svc.on_archive_task_completed(
            models.RunnerTask(run_id="missing", action=constants.RunnerTaskActionArchivePreview)
        )
        await svc.on_archive_task_completed(
            models.RunnerTask(
                run_id=runner_preview.run_id,
                action=constants.RunnerTaskActionArchivePreview,
                status=constants.RunnerTaskSuccess,
            )
        )
        await svc.on_archive_task_completed(
            models.RunnerTask(
                run_id=ready.run_id,
                action=constants.RunnerTaskActionArchivePreview,
                status=constants.RunnerTaskSuccess,
            )
        )
        assert len(host.released) == 1


async def test_preview_archive_and_serve(tmp_path) -> None:
    workspace = str(tmp_path / "workspace")
    os.makedirs(os.path.join(workspace, "dist", "assets"), exist_ok=True)
    write_fixture(
        workspace,
        "dist/index.html",
        '<html><head></head><body><script src="/assets/app.js"></script></body></html>',
    )
    write_fixture(workspace, "dist/assets/app.js", 'console.log("/assets/x.png")')
    async with preview_service() as (svc, st):
        run = models.Run(
            id="run-serve",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(
                    enabled=True,
                    kind="static",
                    source_path="dist",
                    index_file="index.html",
                    spa_fallback=True,
                )
            ),
        )
        await st.runs.put_run(run)
        now = _now()
        preview = models.RunPreview(
            id="preview-serve",
            run_id=run.id,
            kind=constants.PreviewKindStatic,
            status=constants.PreviewPending,
            source_path="dist",
            entry_file="index.html",
            spa_fallback=True,
            created_at=now,
            updated_at=now,
        )
        await st.previews.put_preview(preview)
        svc.cfg.finalization_timeout = 0.0
        await svc.archive_local(run, preview, workspace)
        with pytest.raises(ErrPreviewBusy):
            await svc.archive_local(run, preview, workspace)
        ready = await st.previews.preview(preview.id)
        assert ready is not None
        await svc.skip(run, "must not replace ready")
        preserved = await st.previews.preview(preview.id)
        assert preserved is not None and preserved.status == constants.PreviewReady
        _session, public_url = await svc.create_session(
            ready, FakeRequest("GET", "https://preview.example/", host="preview.example"), ""
        )
        token = public_url.removeprefix("https://preview.example/preview/").removesuffix("/")
        for target in (
            "/preview/" + token + "/",
            "/preview/" + token + "/assets/app.js",
            "/preview/" + token + "/missing-route",
        ):
            req = FakeRequest(
                "GET",
                "https://preview.example" + target,
                headers={"Accept": "text/html"},
                host="preview.example",
            )
            rr = await svc.serve_http(req)
            assert rr.status_code == 200, target
        req = FakeRequest(
            "GET",
            "https://preview.example/preview/" + token,
            host="preview.example",
        )
        rr = await svc.serve_http(req)
        assert rr.status_code == 302


def test_archive_rejection_matrix(tmp_path) -> None:
    workspace = str(tmp_path / "workspace")
    dist = os.path.join(workspace, "dist")
    os.makedirs(dist, exist_ok=True)
    index = os.path.join(dist, "index.html")
    with open(index, "w", encoding="utf-8") as handle:
        handle.write("0123456789")
    app = os.path.join(dist, "app.js")
    with open(app, "w", encoding="utf-8") as handle:
        handle.write("x")
    limits = Limits(max_files=10, max_compressed=1 << 20, max_expanded=1 << 20)
    cases = [
        ("../dist", "index.html", limits, PreviewError),
        ("dist", "../index.html", limits, PreviewError),
        ("missing", "index.html", limits, PreviewError),
        ("dist/index.html", "index.html", limits, (PreviewError, ValueError)),
        ("dist", "missing.html", limits, ErrMissingIndex),
        (
            "dist",
            "index.html",
            Limits(max_files=1, max_compressed=1 << 20, max_expanded=1 << 20),
            ErrLimitExceeded,
        ),
        (
            "dist",
            "index.html",
            Limits(max_files=10, max_compressed=1 << 20, max_expanded=1),
            ErrLimitExceeded,
        ),
        (
            "dist",
            "index.html",
            Limits(max_files=10, max_compressed=1, max_expanded=1 << 20),
            ErrLimitExceeded,
        ),
    ]
    for source, entry, case_limits, want in cases:
        with pytest.raises(want):
            archive_dir(workspace, source, entry, case_limits, io.BytesIO())
    link = os.path.join(dist, "link")
    try:
        os.symlink("index.html", link)
    except OSError as exc:
        pytest.skip(f"symlink unavailable: {exc}")
    with pytest.raises(ErrUnsupportedEntry):
        archive_dir(workspace, "dist", "index.html", limits, io.BytesIO())
    os.remove(link)
    hard = os.path.join(dist, "hard")
    try:
        os.link(index, hard)
    except OSError as exc:
        pytest.skip(f"hardlink unavailable: {exc}")
    with pytest.raises(ErrUnsupportedEntry):
        archive_dir(workspace, "dist", "index.html", limits, io.BytesIO())
    counter = archive_mod._CountingHashReader(io.BytesIO(b"abc"), 2)
    with pytest.raises(ErrLimitExceeded):
        counter.read(3)


def test_tar_inspection_and_extraction_matrix(tmp_path) -> None:
    limits = Limits(max_files=4, max_compressed=1 << 20, max_expanded=1 << 20)
    valid = _make_bundle(
        [
            (_tar_header("assets/", mode=0o755, kind=tarfile.DIRTYPE), None),
            (_tar_header("index.html", size=2, mode=0o644), b"ok"),
        ]
    )
    result = inspect_tar_zst(io.BytesIO(valid), "index.html", limits)
    assert result.file_count == 1
    dest = str(tmp_path / "expanded")
    extract_tar_zst(io.BytesIO(valid), dest, limits)
    with open(os.path.join(dest, "index.html"), encoding="utf-8") as handle:
        assert handle.read() == "ok"
    assert read_tar_zst_member(io.BytesIO(valid), "index.html", limits) == b"ok"
    with pytest.raises(FileNotFoundError):
        read_tar_zst_member(io.BytesIO(valid), "missing", limits)

    special_header = _tar_header("link", kind=tarfile.SYMTYPE)
    special_header.linkname = "index.html"
    special = _make_bundle([(special_header, None)])
    with pytest.raises(ErrUnsupportedEntry):
        inspect_tar_zst(io.BytesIO(special), "index.html", limits)
    with pytest.raises(ErrUnsupportedEntry):
        extract_tar_zst(io.BytesIO(special), str(tmp_path / "x"), limits)
    with pytest.raises(ErrUnsupportedEntry):
        read_tar_zst_member(io.BytesIO(special), "link", limits)

    with pytest.raises(PreviewError):
        inspect_tar_zst(io.BytesIO(b"bad"), "index.html", limits)
    with pytest.raises(ErrMissingIndex):
        inspect_tar_zst(io.BytesIO(valid), "missing", limits)
    one_byte = Limits(max_files=1, max_compressed=1, max_expanded=1)
    with pytest.raises(PreviewError):
        inspect_tar_zst(io.BytesIO(valid), "index.html", one_byte)
    with pytest.raises(ErrLimitExceeded):
        extract_tar_zst(io.BytesIO(valid), str(tmp_path / "limited"), one_byte)
    with pytest.raises(ErrLimitExceeded):
        read_tar_zst_member(io.BytesIO(valid), "index.html", one_byte)
    with pytest.raises(PreviewError):
        extract_tar_zst(io.BytesIO(b"bad"), str(tmp_path / "bad"), limits)
    with pytest.raises(PreviewError):
        read_tar_zst_member(io.BytesIO(b"bad"), "index.html", limits)

    with pytest.raises(ErrMissingIndex):
        write_download_zip(None, io.BytesIO(valid), "missing.html", limits, io.BytesIO())
    with pytest.raises(ErrUnsupportedEntry):
        write_download_zip(None, io.BytesIO(special), "link", limits, io.BytesIO())
    duplicate = _make_bundle(
        [
            (_tar_header("index.html", size=1), b"a"),
            (_tar_header("index.html", size=1), b"b"),
        ]
    )
    with pytest.raises(PreviewError):
        write_download_zip(
            None, io.BytesIO(duplicate), "index.html", limits, io.BytesIO()
        )
    with pytest.raises(ErrLimitExceeded):
        write_download_zip(
            None,
            io.BytesIO(valid),
            "index.html",
            Limits(max_files=1, max_expanded=1),
            io.BytesIO(),
        )
    with pytest.raises(PreviewCanceledError):
        write_download_zip(
            CanceledContext(), io.BytesIO(valid), "index.html", limits, io.BytesIO()
        )


async def test_db_store_validation() -> None:
    async with preview_service() as (svc, _st):
        store = DBStore(svc.repo)
        with pytest.raises(PreviewCanceledError):
            await store.put("x", io.BytesIO(b"x"), 1, "", ctx=CanceledContext())
        with pytest.raises(ValueError):
            await store.put("x", io.BytesIO(b"x"), 2, "")
        with pytest.raises(PreviewError):
            await store.put("x", RaisingReader(), 0, "")
        with pytest.raises(RuntimeError):
            archive_mod.contains_any(RaisingReader(), [b"needle"])
        with pytest.raises(ValueError):
            await store.put("x", io.BytesIO(b"x"), 1, "0" * 64)
        await store.put("", io.BytesIO(b"blob"), 0, "")
        with pytest.raises(ErrPreviewNotFound):
            await store.open("missing")
        with pytest.raises(PreviewCanceledError):
            await store.open("missing", ctx=CanceledContext())
        with pytest.raises(PreviewCanceledError):
            await store.delete("missing", ctx=CanceledContext())
        await store.delete("missing")


async def test_preview_service_lifecycle() -> None:
    async with preview_service() as (svc, st):
        now = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        svc.now = lambda: now
        run = models.Run(
            id="run-cvs",
            status="succeeded",
            workflow_snapshot=models.WorkflowDefinition(
                project_id="p",
                preview=models.PreviewContract(
                    enabled=True,
                    kind="static",
                    source_path="dist",
                    index_file="index.html",
                ),
            ),
        )
        await st.runs.put_run(run)
        assert await svc.begin_finalization(run)
        preview = await st.previews.preview_by_run(run.id)
        assert preview is not None and preview.status == constants.PreviewPending
        assert await svc.begin_finalization(run)
        await svc.fail(preview, RuntimeError("x" * 900))
        preview = await st.previews.preview(preview.id)
        assert preview is not None
        assert preview.status == constants.PreviewFailed
        assert len(preview.error_text) == 800
        await svc.fail(preview, None)
        await svc.fail(preview, ErrPreviewBusy())
        await svc.skip(run, "")


async def test_preview_sessions_and_delete() -> None:
    async with preview_service() as (svc, st):
        run = models.Run(id="run-session")
        await st.runs.put_run(run)
        now = _now()
        preview = models.RunPreview(
            id="preview-session",
            run_id=run.id,
            kind=constants.PreviewKindStatic,
            status=constants.PreviewReady,
            storage_key="blob",
            backend_url="https://api.example/default",
            created_at=now,
            updated_at=now,
        )
        await st.previews.put_preview(preview)
        req = FakeRequest("GET", "http://internal/x", host="internal")
        with pytest.raises(PreviewError):
            await svc.create_session(models.RunPreview(status=constants.PreviewPending), req, "")
        with pytest.raises(DomainError):
            await svc.create_session(preview, req, "://bad")
        req.headers["X-Forwarded-Proto"] = "https, http"
        session, public_url = await svc.create_session(preview, req, "")
        assert public_url.startswith("https://preview.example/preview/")
        token = public_url.removeprefix("https://preview.example/preview/").removesuffix("/")
        _session, got, ok = await svc.lookup_session(token)
        assert ok and got.id == preview.id
        await svc.renew_session(session)
        await svc.set_preview_backend(preview.id, "https://other.example/path#frag")
        await svc.set_preview_backend(preview.id, "")
        with pytest.raises(ErrPreviewNotFound):
            await svc.set_preview_backend("missing", "")
        with pytest.raises(DomainError):
            await svc.set_preview_backend(preview.id, "ftp://bad.example")
        _session, _preview, ok = await svc.lookup_session("not-a-token")
        assert not ok
        expired_session, expired_url = await svc.create_session(preview, req, "")
        _ = expired_session
        expired_token = expired_url.removeprefix("https://preview.example/preview/").removesuffix("/")
        real_now = _now()
        svc.now = lambda: real_now + dt.timedelta(hours=1)
        _session, _preview, ok = await svc.lookup_session(expired_token)
        assert not ok
        svc.now = None
        expired_preview = dataclasses.replace(
            preview, expires_at=_now() - dt.timedelta(minutes=1)
        )
        with pytest.raises(ErrPreviewExpired):
            await svc.open_download(expired_preview, None)
        with pytest.raises(PreviewCanceledError):
            await svc.open_download(preview, CanceledContext())
        await svc.revoke_session(session.id)
        _session, _preview, ok = await svc.lookup_session(token)
        assert not ok
        host = PreviewHost()
        svc.set_host(host)
        await svc.delete_for_run(run.id)
        assert len(host.cancelled) == 1
        await svc.delete_for_run("missing")
        assert len(host.cancelled) == 1


async def test_preview_reconcile_and_helpers() -> None:
    empty = Service(None, None, Config())
    assert not await empty.begin_finalization(models.Run())
    assert empty.config() == Config()
    async with preview_service() as (svc, st):
        svc.now = None
        assert svc.clock().year > 1
        assert not await svc.begin_finalization(models.Run(id="no-contract"))
        fallback = Service(svc.repo, None, Config())
        assert fallback.public_url("a" * 32, None).startswith("https://127.0.0.1/")
        now = _now()
        svc.now = lambda: now
        missing = models.RunPreview(
            id="missing-run", run_id="none", status=constants.PreviewPending, created_at=now
        )
        await st.previews.put_preview(missing)
        run = models.Run(id="expired-run")
        await st.runs.put_run(run)
        expired = models.RunPreview(
            id="expired-preview",
            run_id=run.id,
            status=constants.PreviewReady,
            storage_key="key",
            expires_at=now - dt.timedelta(minutes=1),
            created_at=now - dt.timedelta(hours=1),
        )
        await st.previews.put_preview(expired)
        await svc.reconcile()
        got = await st.previews.preview(missing.id)
        assert got is not None and got.status == constants.PreviewFailed
        got = await st.previews.preview(expired.id)
        assert got is not None and got.status == constants.PreviewExpired
        assert svc.config().max_files == 20
        assert svc.clock().year > 1
        assert Service(None, None, Config()).config() == Config()
        plain, digest = new_opaque_token()
        assert token_hash_equal(plain, digest)
        assert not token_hash_equal("other", digest)
        req = FakeRequest("GET", "http://host.example/x", host="host.example")
        other = Service(svc.repo, None, Config())
        assert other.public_url("t", req) == "http://host.example/preview/t/"