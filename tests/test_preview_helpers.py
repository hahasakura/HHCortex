"""Preview configuration, tar member, extraction and download helper tests."""

from __future__ import annotations

import io
import os
import tarfile
import zipfile
from types import SimpleNamespace

import pytest

from hhcortex.preview import (
    DEFAULT_MAX_COMPRESSED,
    DEFAULT_MAX_EXPANDED,
    DEFAULT_MAX_FILES,
    DEFAULT_RETENTION,
    DEFAULT_SESSION_TTL,
    HARD_MAX_COMPRESSED,
    HARD_MAX_EXPANDED,
    HARD_MAX_FILES,
    MAX_RETENTION,
    Config,
    ErrLimitExceeded,
    ErrUnsafePath,
    ErrUnsupportedEntry,
    FileEntry,
    Limits,
    load_config,
    split_public_url,
)
from hhcortex.preview import archive as archive_mod
from hhcortex.preview import config as config_mod
from hhcortex.preview import devserver as devserver_mod
from hhcortex.preview import download as download_mod
from hhcortex.preview import gateway as gateway_mod
from hhcortex.preview import path as path_mod


def test_positive_int_from_env_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "AGENTFLOW_PREVIEW_TEST_ENV_INT"
    cases = [
        ("", 7, 8),
        ("   ", 7, 8),
        ("42", 42, 42),
        (" 13 ", 13, 13),
        ("0", 7, 8),
        ("-5", 7, 8),
        ("12abc", 7, 8),
        ("1.5", 7, 8),
        ("9999999999", 9999999999, 9999999999),
        ("99999999999999999999", 7, 8),
    ]
    for raw, want_int, want64 in cases:
        monkeypatch.setenv(key, raw)
        assert config_mod.int_from_env(key, 7) == want_int
        assert config_mod.int64_from_env(key, 8) == want64


def test_positive_int_from_env_respects_bit_size(monkeypatch: pytest.MonkeyPatch) -> None:
    key = "AGENTFLOW_PREVIEW_TEST_ENV_BITS"
    monkeypatch.setenv(key, "70000")
    assert config_mod._positive_int_from_env(key, 3, 16) == 3
    assert config_mod._positive_int_from_env(key, 3, 32) == 70000


def test_contains_index() -> None:
    entries = [
        FileEntry(abs="", name="assets/app.js", mode=0, size=0),
        FileEntry(abs="", name="index.html", mode=0, size=0),
        FileEntry(abs="", name="sub/index.html", mode=0, size=0),
    ]
    assert archive_mod.contains_index(entries, "index.html") is True
    assert archive_mod.contains_index(entries, "sub/index.html") is True
    assert archive_mod.contains_index(entries, "home.html") is False
    assert archive_mod.contains_index(entries, "INDEX.html") is False
    assert archive_mod.contains_index([], "index.html") is False


def test_insert_after_head_open() -> None:
    cases = [
        ("<html><head></head></html>", "<html><head>T</head></html>", True),
        ("<HTML><HEAD></HEAD></HTML>", "<HTML><HEAD>T</HEAD></HTML>", True),
        ('<head lang="en"><title>x</title></head>', '<head lang="en">T<title>x</title></head>', True),
        ('<head lang="en"></head><head>', '<head lang="en"></head><head>T', True),
        ("<body>x</body>", "<body>x</body>", False),
        ('<head lang="en"', '<head lang="en"', False),
        ("<header>x</header>", "<header>x</header>", False),
    ]
    for html, want, ok in cases:
        got, got_ok = gateway_mod.insert_after_head_open(html, "T")
        assert (got, got_ok) == (want, ok)


def test_insert_before_head_close() -> None:
    cases = [
        ("<head><title>x</title></head><body>", "<head><title>x</title>T</head><body>", True),
        ("<HEAD></HEAD>", "<HEAD>T</HEAD>", True),
        ("<head><body>", "<head><body>", False),
    ]
    for html, want, ok in cases:
        got, got_ok = gateway_mod.insert_before_head_close(html, "T")
        assert (got, got_ok) == (want, ok)


def test_head_injectors_keep_placement() -> None:
    prefix = "/preview/x"
    base = '<base href="/preview/x/">'
    expected_base = {
        "<head></head>": "<head>" + base + "</head>",
        '<HEAD class="a"></HEAD>': '<HEAD class="a">' + base + "</HEAD>",
        "<head": base + "<head",
        "<p>x</p>": base + "<p>x</p>",
    }
    for html, want in expected_base.items():
        assert gateway_mod.inject_base_tag(html, prefix) == want

    viewport = gateway_mod.inject_preview_viewport("<head><title>t</title></head>")
    assert viewport.startswith("<head><title>t</title><style data-af-preview-viewport>")
    assert viewport.endswith("</style></head>")

    backend = gateway_mod.inject_preview_backend(
        '<html><head lang="en"><title>t</title></head></html>', prefix, "https://api.example"
    )
    assert backend.startswith('<html><head lang="en"><script data-af-preview-backend>')
    assert backend.endswith("</script><title>t</title></head></html>")
    fallback = gateway_mod.inject_preview_backend("<head", prefix, "https://api.example")
    assert fallback.startswith("<script data-af-preview-backend>")
    assert fallback.endswith("</script><head")

    history = gateway_mod.inject_preview_history("<head><title>t</title></head>", prefix, False)
    assert history.startswith("<head><title>t</title><script data-af-preview-history>")
    assert history.endswith("</script></head>")

    checks = [
        ("<head lang=\"en\"></head>", "<head lang=\"en\"><script data-af-dev-server>", "</script></head>"),
        (
            '<html lang="en"><body></body></html>',
            '<html lang="en"><script data-af-dev-server>',
            "</script><body></body></html>",
        ),
        ("<p>x</p>", "<script data-af-dev-server>", "</script><p>x</p>"),
    ]
    for html, start, end in checks:
        got = devserver_mod.inject_dev_server_intercept(html, prefix, 5173)
        assert got.startswith(start)
        assert got.endswith(end)


def _tar_info(name: str, typeflag=tarfile.REGTYPE, linkname: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name=name)
    info.type = typeflag
    info.linkname = linkname
    return info


def test_tar_regular_member() -> None:
    cases = [
        ("directory", _tar_info("assets/", tarfile.DIRTYPE), "", True, None),
        ("regular", _tar_info("./assets/app.js", tarfile.REGTYPE), "assets/app.js", False, None),
        ("legacy regular", _tar_info("index.html", tarfile.AREGTYPE), "index.html", False, None),
        (
            "symlink",
            _tar_info("index.html", tarfile.SYMTYPE, "secret"),
            "",
            False,
            ErrUnsupportedEntry,
        ),
        (
            "hardlink",
            _tar_info("index.html", tarfile.LNKTYPE, "secret"),
            "",
            False,
            ErrUnsupportedEntry,
        ),
    ]
    for _name, hdr, want_name, want_skip, want_err in cases:
        if want_err is not None:
            with pytest.raises(want_err):
                archive_mod.tar_regular_member(hdr)
            continue
        name, skip = archive_mod.tar_regular_member(hdr)
        assert (name, skip) == (want_name, want_skip)
    with pytest.raises(ErrUnsafePath):
        archive_mod.tar_regular_member(_tar_info("../escape.html"))


def test_check_tar_file_count_and_expanded_size() -> None:
    archive_mod.check_tar_file_count(100, Limits())
    archive_mod.check_tar_file_count(2, Limits(max_files=2))
    with pytest.raises(ErrLimitExceeded) as info:
        archive_mod.check_tar_file_count(3, Limits(max_files=2))
    assert str(info.value) == str(ErrLimitExceeded()) + ": more than 2 files"

    archive_mod.check_expanded_size(1 << 40, Limits())
    archive_mod.check_expanded_size(10, Limits(max_expanded=10))
    with pytest.raises(ErrLimitExceeded) as info:
        archive_mod.check_expanded_size(11, Limits(max_expanded=10))
    assert str(info.value) == str(ErrLimitExceeded()) + ": expanded size"


def test_extract_tar_member_writes_nested_file(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    archive_mod.extract_tar_member(io.BytesIO(b"hello, preview!"), str(root), "assets/js/app.js", 5)
    assert (root / "assets" / "js" / "app.js").read_bytes() == b"hello"


def test_extract_tar_member_reports_short_body(tmp_path) -> None:
    with pytest.raises(ValueError, match="extracted index.html size mismatch"):
        archive_mod.extract_tar_member(io.BytesIO(b"abc"), str(tmp_path), "index.html", 10)


def test_extract_tar_member_refuses_existing_file(tmp_path) -> None:
    (tmp_path / "index.html").write_bytes(b"old")
    with pytest.raises(FileExistsError):
        archive_mod.extract_tar_member(io.BytesIO(b"new"), str(tmp_path), "index.html", 3)


def test_extract_tar_member_fails_when_parent_is_file(tmp_path) -> None:
    (tmp_path / "assets").write_bytes(b"file")
    with pytest.raises(OSError) as info:
        archive_mod.extract_tar_member(io.BytesIO(b"body"), str(tmp_path), "assets/app.js", 4)
    assert "size mismatch" not in str(info.value)
    assert (tmp_path / "assets").read_bytes() == b"file"


class _ReadFailure(Exception):
    pass


class _FailAfterReader:
    def __init__(self) -> None:
        self._chunks = [b"ab"]
        self._raised = False

    def read(self, _size: int = -1) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        if not self._raised:
            self._raised = True
            raise _ReadFailure("zstd: corrupt input")
        return b""


def test_extract_tar_member_propagates_read_error(tmp_path) -> None:
    with pytest.raises(_ReadFailure, match="zstd: corrupt input"):
        archive_mod.extract_tar_member(_FailAfterReader(), str(tmp_path), "index.html", 10)
    assert (tmp_path / "index.html").read_bytes() == b"ab"


def test_download_entry_name_skips_directories() -> None:
    name, skip = download_mod.download_entry_name(_tar_info("assets/", tarfile.DIRTYPE))
    assert (name, skip) == ("", True)


def test_download_entry_name_rejects_non_regular_entries() -> None:
    headers = [
        _tar_info("link", tarfile.SYMTYPE, "index.html"),
        _tar_info("hard", tarfile.LNKTYPE, "index.html"),
        _tar_info("fifo", tarfile.FIFOTYPE),
        _tar_info("reg-with-link", tarfile.REGTYPE, "index.html"),
    ]
    for hdr in headers:
        with pytest.raises(ErrUnsupportedEntry) as info:
            download_mod.download_entry_name(hdr)
        assert str(info.value) == ErrUnsupportedEntry.default_message


def test_download_entry_name_sanitizes_regular_files() -> None:
    for typ in (tarfile.REGTYPE, tarfile.AREGTYPE):
        name, skip = download_mod.download_entry_name(_tar_info("./assets/app.js", typ))
        assert (name, skip) == ("assets/app.js", False)
    with pytest.raises(ErrUnsafePath):
        download_mod.download_entry_name(_tar_info("../escape.js"))


def test_copy_download_member_writes_deflated_member() -> None:
    import datetime as dt

    modified = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC).timestamp()
    body = "body{color:red}"
    hdr = _tar_info("assets/app.css")
    hdr.size = len(body)
    hdr.mtime = modified
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        download_mod.copy_download_member(None, zf, io.BytesIO(body.encode()), "assets/app.css", hdr)
    with zipfile.ZipFile(io.BytesIO(out.getvalue())) as zr:
        infos = zr.infolist()
        assert len(infos) == 1
        file = infos[0]
        assert file.filename == "assets/app.css"
        assert file.compress_type == zipfile.ZIP_DEFLATED
        assert (file.external_attr >> 16) & 0o777 == 0o644
        assert file.date_time == (2026, 1, 2, 3, 4, 4)
        extra = file.extra
        assert extra[:4] == b"UT\x05\x00"
        assert int.from_bytes(extra[5:9], "little") == int(modified)
        assert zr.read(file.filename) == body.encode()


def test_copy_download_member_rejects_size_mismatch() -> None:
    hdr = _tar_info("index.html")
    hdr.size = 10
    with zipfile.ZipFile(io.BytesIO(), "w") as zf, pytest.raises(download_mod.PreviewError) as info:
        download_mod.copy_download_member(None, zf, io.BytesIO(b"short"), "index.html", hdr)
    assert str(info.value) == 'preview file "index.html" size mismatch'


def test_copy_download_member_honors_canceled_context() -> None:
    hdr = _tar_info("index.html")
    hdr.size = 2
    with zipfile.ZipFile(io.BytesIO(), "w") as zf, pytest.raises(download_mod.PreviewCanceledError):
        download_mod.copy_download_member(
            SimpleNamespace(cancelled=lambda: True), zf, io.BytesIO(b"ok"), "index.html", hdr
        )


def test_preview_config_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = [
        ("preview.example.com/path?q=1", "https", "preview.example.com", True),
        ("http://localhost:8080/x", "http", "localhost:8080", True),
        ("", "", "", False),
        ("ftp://example.com", "", "", False),
        ("https://user@example.com", "", "", False),
        ("://bad", "", "", False),
    ]
    for raw, scheme, host, ok in cases:
        assert split_public_url(raw) == (scheme, host, ok)

    monkeypatch.setenv("AGENTFLOW_PREVIEW_PUBLIC_URL", "http://preview.example.test/base")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_FILES", "123")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_COMPRESSED", "456")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_EXPANDED", "789")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_TTL", "2h")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_FINALIZE_TIMEOUT", "90")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_SESSION_TTL", "bad")
    cfg = load_config()
    assert cfg.public_scheme == "http"
    assert cfg.public_host == "preview.example.test"
    assert cfg.max_files == 123
    assert cfg.max_compressed == 456
    assert cfg.max_expanded == 789
    assert cfg.default_retention == 7200.0
    assert cfg.finalization_timeout == 90.0
    assert cfg.session_ttl == DEFAULT_SESSION_TTL

    for key in (
        "AGENTFLOW_PREVIEW_MAX_FILES",
        "AGENTFLOW_PREVIEW_MAX_COMPRESSED",
        "AGENTFLOW_PREVIEW_MAX_EXPANDED",
        "AGENTFLOW_PREVIEW_TTL",
    ):
        monkeypatch.setenv(key, "-1")
    cfg = load_config()
    assert cfg.max_files == DEFAULT_MAX_FILES
    assert cfg.max_compressed == DEFAULT_MAX_COMPRESSED
    assert cfg.max_expanded == DEFAULT_MAX_EXPANDED
    assert cfg.default_retention == DEFAULT_RETENTION

    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_FILES", "999999")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_COMPRESSED", "9999999999")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_EXPANDED", "9999999999")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_TTL", "1000h")
    cfg = load_config()
    assert cfg.max_files == DEFAULT_MAX_FILES
    assert cfg.max_compressed == DEFAULT_MAX_COMPRESSED
    assert cfg.max_expanded == DEFAULT_MAX_EXPANDED
    assert cfg.default_retention == DEFAULT_RETENTION

    monkeypatch.setenv("CVS_INT", "")
    assert config_mod.int_from_env("CVS_INT", 7) == 7
    assert config_mod.int64_from_env("CVS_INT", 8) == 8
    assert config_mod.duration_from_env("CVS_INT", 1.0) == 1.0
    monkeypatch.setenv("CVS_INT", "nonsense")
    assert config_mod.int_from_env("CVS_INT", 7) == 7
    assert config_mod.int64_from_env("CVS_INT", 8) == 8

    assert path_mod.valid_session_token("g" * 32) is False
    assert path_mod.valid_session_token("a" * 31) is False
    for member in ("", "/absolute", "../escape", "."):
        with pytest.raises(path_mod.PreviewError):
            path_mod.sanitize_archive_member(member)


def test_load_config_and_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_PREVIEW_PUBLIC_URL", "http://preview.example/path?q=1")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_FILES", "50001")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_COMPRESSED", "bad")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_MAX_EXPANDED", "1")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_TTL", "15m")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_FINALIZE_TIMEOUT", "12")
    monkeypatch.setenv("AGENTFLOW_PREVIEW_SESSION_TTL", "-1")
    cfg = load_config()
    assert (cfg.public_scheme, cfg.public_host) == ("http", "preview.example")
    assert cfg.max_files == DEFAULT_MAX_FILES
    assert cfg.max_compressed == DEFAULT_MAX_COMPRESSED
    assert cfg.max_expanded == 1
    assert cfg.default_retention == 900.0
    assert cfg.finalization_timeout == 12.0
    assert cfg.session_ttl == DEFAULT_SESSION_TTL
    for raw in ("", "ftp://host", "https://u:p@host", "://bad"):
        assert split_public_url(raw)[2] is False
    assert split_public_url("example.com") == ("https", "example.com", True)
    assert HARD_MAX_FILES == 50000
    assert HARD_MAX_COMPRESSED == (500 << 20)
    assert HARD_MAX_EXPANDED == (2 << 30)
    assert MAX_RETENTION == 30 * 24 * 3600.0
    _ = (os, Config)