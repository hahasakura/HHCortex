"""Script-based CLI installer helpers."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from typing import Any, BinaryIO
from urllib.parse import urljoin, urlsplit

import httpx

from .claude_install import file_is_executable, run_combined
from .cli_install_progress import (
    CLI_INSTALL_DOWNLOADING,
    CLI_INSTALL_INSTALLING,
    CLI_INSTALL_VERIFYING,
    CLIInstallProgress,
    CLIInstallReporter,
    report_phase,
)
from .cli_ondemand import OnDemandCLI, install_command_error

CLI_INSTALLER_TIMEOUT = 45.0

# Tests may replace this with an httpx.MockTransport or AsyncBaseTransport.
cli_installer_transport: httpx.AsyncBaseTransport | None = None

_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


async def install_script_cli(
    ctx: Any, spec: OnDemandCLI, home: str, report: CLIInstallReporter | None
) -> str:
    bash = shutil.which("bash")
    if bash is None:
        raise RuntimeError("服务器上没有 bash，无法安装")
    try:
        fd, path = tempfile.mkstemp(prefix="hhcortex-cli-installer-")
    except OSError as exc:
        raise RuntimeError(str(exc)) from exc
    handle: BinaryIO = os.fdopen(fd, "w+b")
    try:
        download_error: BaseException | None = None
        try:
            await download_cli_installer(ctx, spec.installer_url, handle, report)
        except Exception as exc:
            download_error = exc
        close_error: BaseException | None = None
        try:
            handle.close()
        except OSError as exc:
            close_error = exc
        if download_error is not None or close_error is not None:
            parts = [str(err) for err in (download_error, close_error) if err is not None]
            raise RuntimeError("下载官方安装脚本失败：" + "\n".join(parts))
        env = dict(os.environ)
        env["HOME"] = home
        report_phase(report, CLI_INSTALL_INSTALLING)
        out, err = await run_combined([bash, "-o", "pipefail", path], env=env)
        if err is not None:
            raise RuntimeError(install_command_error(ctx, err, out))
        report_phase(report, CLI_INSTALL_VERIFYING)
        binary_path = os.path.join(home, ".local", "bin", spec.binary)
        if not file_is_executable(binary_path):
            raise RuntimeError(f"安装后没有找到可执行文件 {spec.binary}")
        return binary_path
    finally:
        try:
            handle.close()
        except OSError:
            pass
        try:
            os.remove(path)
        except OSError:
            pass


def _ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    is_set = getattr(ctx, "is_set", None)
    if callable(is_set):
        try:
            return bool(is_set())
        except Exception:
            return False
    cancelled = getattr(ctx, "cancelled", None)
    if callable(cancelled):
        try:
            return bool(cancelled())
        except Exception:
            return False
    return False


async def download_cli_installer(
    ctx: Any, url: str, file: BinaryIO, report: CLIInstallReporter | None
) -> None:
    """Retry a failed transfer once, without keeping any bytes from that attempt."""
    try:
        await fetch_cli_installer(ctx, url, file, report)
        return
    except Exception:
        if _ctx_cancelled(ctx):
            raise RuntimeError("context canceled") from None
    waited = 0.0
    while waited < 1.0:
        if _ctx_cancelled(ctx):
            raise RuntimeError("context canceled")
        step = min(0.05, 1.0 - waited)
        await asyncio.sleep(step)
        waited += step
    file.truncate(0)
    file.seek(0)
    await fetch_cli_installer(ctx, url, file, report)


class _CLIDownloadProgress:
    """Wraps a binary writer and reports downloaded byte counts."""

    def __init__(self, writer: BinaryIO, total: int, report: CLIInstallReporter) -> None:
        self.writer = writer
        self.total = total
        self.downloaded = 0
        self.report = report

    def update(self) -> None:
        self.report(
            CLIInstallProgress(
                phase=CLI_INSTALL_DOWNLOADING,
                total_bytes=self.total,
                downloaded_bytes=self.downloaded,
            )
        )

    def write(self, data: bytes) -> int:
        written = self.writer.write(data)
        if written > 0:
            self.downloaded += written
            self.update()
        return written


def _total_bytes(response: httpx.Response) -> int:
    header = response.headers.get("content-length", "")
    try:
        value = int(header)
    except ValueError:
        return 0
    return max(value, 0)


async def _send_following_redirects(client: httpx.AsyncClient, url: str) -> httpx.Response:
    current = url
    via: list[str] = []
    while True:
        request = client.build_request("GET", current, headers={"Accept-Encoding": "identity"})
        response = await client.send(request, stream=True)
        location = response.headers.get("location", "")
        if response.status_code not in _REDIRECT_STATUSES or location == "":
            return response
        await response.aclose()
        next_url = urljoin(current, location)
        via.append(current)
        parsed = urlsplit(next_url)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or len(via) >= 10
        ):
            raise RuntimeError("安装脚本下载必须使用 HTTPS")
        current = next_url


async def fetch_cli_installer(
    ctx: Any, url: str, dst: Any, report: CLIInstallReporter | None
) -> None:
    del ctx
    report_phase(report, CLI_INSTALL_DOWNLOADING)
    parsed = urlsplit(url)
    if parsed.scheme == "" or parsed.hostname is None:
        raise RuntimeError(f'parse "{url}": invalid URI for request')
    client = httpx.AsyncClient(
        timeout=CLI_INSTALLER_TIMEOUT,
        follow_redirects=False,
        transport=cli_installer_transport,
    )
    try:
        response = await _send_following_redirects(client, url)
        try:
            if response.status_code != 200:
                raise RuntimeError(f"安装脚本下载失败（HTTP {response.status_code}）")
            total = _total_bytes(response)
            writer: Any = dst
            if report is not None:
                progress = _CLIDownloadProgress(dst, total, report)
                progress.update()
                writer = progress
            async for chunk in response.aiter_raw():
                if not chunk:
                    continue
                writer.write(chunk)
        finally:
            await response.aclose()
    finally:
        await client.aclose()


__all__ = [
    "CLI_INSTALLER_TIMEOUT",
    "cli_installer_transport",
    "download_cli_installer",
    "fetch_cli_installer",
    "install_script_cli",
]