"""CLI installation progress reporting helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

CLI_INSTALL_WAITING = "waiting"
CLI_INSTALL_PREPARING = "preparing"
CLI_INSTALL_DOWNLOADING = "downloading"
CLI_INSTALL_INSTALLING = "installing"
CLI_INSTALL_VERIFYING = "verifying"


@dataclass
class CLIInstallProgress:
    phase: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0

    def to_wire(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.phase != "":
            out["phase"] = self.phase
        if self.downloaded_bytes != 0:
            out["downloadedBytes"] = self.downloaded_bytes
        if self.total_bytes != 0:
            out["totalBytes"] = self.total_bytes
        return out


CLIInstallReporter = Callable[[CLIInstallProgress], None]


def report_phase(report: CLIInstallReporter | None, phase: str) -> None:
    """Phase for a CLI install reporter; skipped for a None reporter."""
    if report is not None:
        report(CLIInstallProgress(phase=phase))