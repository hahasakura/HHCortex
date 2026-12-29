"""Private npm configuration files used by the isolated updater home."""

from __future__ import annotations

import os
import stat as stat_module
import tempfile

from .errors import ManagedCLIError

NPM_CONFIG_CONTENT = "# managed updater: no host npm credentials\n"


def empty_npm_config(path: str) -> None:
    """Atomically replace ``path`` with a private, credential-free config file."""

    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    else:
        if not stat_module.S_ISREG(info.st_mode):
            raise ManagedCLIError("refuse non-regular updater npm config")
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".npmrc-", dir=directory)
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(NPM_CONFIG_CONTENT)
                handle.flush()
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


emptyNPMConfig = empty_npm_config

__all__ = ["NPM_CONFIG_CONTENT", "emptyNPMConfig", "empty_npm_config"]