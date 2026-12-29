"""Verifies installer download progress is reported as soon as the first chunk arrives, before the rest of the transfer completes, for known and unknown Content-Length.

Overlap note: ``tests/test_runtime_agentcli_install.py::test_fetch_cli_installer_reports_progress`` covers final progress values for a single-chunk download with known Content-Length; this file keeps paused-stream partial-progress scenarios and adds the unknown-size (total 0) scenario.

Platform notes: ``httpx.MockTransport`` with an async byte stream replaces a TLS test server, so no real network listener is opened.
"""

from __future__ import annotations

import asyncio
import io
from typing import Any

import httpx
import pytest

from hhcortex.runtime import cli_install_progress, cli_script_install


class _PausedDownload(httpx.AsyncByteStream):
    def __init__(self, release: asyncio.Event) -> None:
        self.release = release

    async def __aiter__(self) -> Any:
        yield b"abc"
        try:
            await asyncio.wait_for(self.release.wait(), timeout=2.0)
        except TimeoutError:
            raise AssertionError(
                "progress callback did not fire before the download finished"
            ) from None
        yield b"def"

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize(
    ("length", "total"),
    [("6", 6), ("", 0)],
    ids=["known size", "unknown size"],
)
async def test_cli_installer_reports_bytes_before_the_download_finishes(
    monkeypatch: pytest.MonkeyPatch, length: str, total: int
) -> None:
    release = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        headers: dict[str, str] = {}
        if length != "":
            headers["Content-Length"] = length
        return httpx.Response(200, headers=headers, stream=_PausedDownload(release))

    monkeypatch.setattr(
        cli_script_install,
        "cli_installer_transport",
        httpx.MockTransport(handler),
    )
    out = io.BytesIO()
    partial: cli_install_progress.CLIInstallProgress | None = None
    latest: cli_install_progress.CLIInstallProgress | None = None

    def report(progress: cli_install_progress.CLIInstallProgress) -> None:
        nonlocal partial, latest
        latest = progress
        if progress.downloaded_bytes == 3:
            partial = progress
            release.set()

    await cli_script_install.fetch_cli_installer(
        None, "https://example.invalid/install.sh", out, report
    )
    assert out.getvalue() == b"abcdef"
    assert partial is not None and latest is not None
    assert partial.phase == cli_install_progress.CLI_INSTALL_DOWNLOADING
    assert partial.total_bytes == total
    assert latest.downloaded_bytes == 6
    assert latest.total_bytes == total
