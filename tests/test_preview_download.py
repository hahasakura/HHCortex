"""Preview download tests."""

from __future__ import annotations

import datetime as dt
import io
import os
import tarfile
import zipfile

import pytest
import zstandard
from test_preview_support import (
    CanceledContext,
    PreviewRepoFacade,
    archive_of,
)

from hhcortex import repo
from hhcortex.domain import constants, models
from hhcortex.preview import (
    Config,
    DBStore,
    ErrLimitExceeded,
    ErrMissingIndex,
    ErrPreviewExpired,
    ErrUnsafePath,
    ErrUnsupportedEntry,
    Limits,
    PreviewCanceledError,
    PreviewError,
    Service,
    inspect_tar_zst,
    write_download_zip,
)

LIMITS = Limits(max_files=20, max_compressed=1 << 20, max_expanded=1 << 20)


def _truncate_limits(limits: Limits) -> Limits:
    return limits.with_defaults(
        Config(max_files=20, max_compressed=1 << 20, max_expanded=1 << 20)
    )


def _bundle(headers: list[tarfile.TarInfo]) -> bytes:
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as archive:
        for hdr in headers:
            if hdr.size > 0:
                body = b"\x00" * hdr.size
                archive.addfile(hdr, io.BytesIO(body))
            else:
                archive.addfile(hdr)
    return zstandard.ZstdCompressor().compress(tar_buf.getvalue())


def _hdr(name: str, typ=tarfile.REGTYPE, linkname: str = "", size: int = 0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.type = typ
    info.linkname = linkname
    info.size = size
    return info


def test_download_zip_preserves_build_files() -> None:
    files: dict[str, str | bytes] = {
        "index.html": '<script src="/assets/app.js"></script>',
        "assets/app.js": 'fetch("/api/items")',
        "assets/app.css": "body{color:red}",
        "images/logo.bin": b"\x00\xff\x01",
    }
    out = io.BytesIO()
    write_download_zip(None, io.BytesIO(archive_of(LIMITS, files)), "index.html", LIMITS, out)
    with zipfile.ZipFile(io.BytesIO(out.getvalue())) as zr:
        assert len(zr.infolist()) == len(files)
        for file in zr.infolist():
            want = files[file.filename]
            if isinstance(want, str):
                want = want.encode()
            assert zr.read(file.filename) == want


def test_download_zip_rejects_invalid_bundles() -> None:
    cases = [
        ("traversal", [_hdr("../index.html")], Limits(), ErrUnsafePath),
        (
            "symlink",
            [_hdr("index.html", tarfile.SYMTYPE, "secret")],
            Limits(),
            ErrUnsupportedEntry,
        ),
        (
            "hardlink",
            [_hdr("index.html", tarfile.LNKTYPE, "secret")],
            Limits(),
            ErrUnsupportedEntry,
        ),
        ("file count", [_hdr("index.html"), _hdr("app.js")], Limits(max_files=1), ErrLimitExceeded),
        ("expanded size", [_hdr("index.html", size=2)], Limits(max_expanded=1), ErrLimitExceeded),
        ("missing index", [_hdr("app.js")], Limits(), ErrMissingIndex),
        ("duplicate file", [_hdr("index.html"), _hdr("index.html")], Limits(), None),
    ]
    for name, headers, limits, want in cases:
        bundle = _bundle(headers)
        try:
            write_download_zip(
                None, io.BytesIO(bundle), "index.html", _truncate_limits(limits), io.BytesIO()
            )
        except Exception as exc:
            if want is None:
                assert isinstance(exc, PreviewError)
            else:
                assert isinstance(exc, want), f"{name}: got {type(exc).__name__}: {exc}"
        else:
            assert want is None, f"{name}: expected {want}"
    with pytest.raises(PreviewError):
        write_download_zip(None, io.BytesIO(b"not a bundle"), "index.html", Limits(), io.BytesIO())


async def test_download_closes_temporary_file_and_honors_cancellation() -> None:
    st = await repo.open_test()
    try:
        facade = PreviewRepoFacade(st)
        blob = archive_of(LIMITS, {"index.html": "hello"})
        db = DBStore(facade)
        await db.put("", io.BytesIO(blob), len(blob), "")
        result = inspect_tar_zst(io.BytesIO(blob), "index.html", LIMITS)
        p = models.RunPreview(
            id="download",
            run_id="download",
            status=constants.PreviewReady,
            storage_key=result.storage_key,
            entry_file="index.html",
        )
        await st.previews.put_preview(p)
        svc = Service(facade, db, Config())
        download = await svc.OpenDownload(p)
        name = download.name
        download.close()
        assert not os.path.exists(name)

        with pytest.raises(PreviewCanceledError):
            await svc.OpenDownload(p, CanceledContext())

        p.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)
        with pytest.raises(ErrPreviewExpired):
            await svc.OpenDownload(p)
    finally:
        await st.close()