"""Dockerfile artifact change times (ctime on Linux and macOS).

Both implementations use the inode change time (Ctim / Ctimespec).
"""

from __future__ import annotations

import os


def artifact_change_time(info: os.stat_result) -> int:
    """Return the change time in nanoseconds."""
    return int(info.st_ctime_ns)


__all__ = ["artifact_change_time"]