"""Scrub agent-written Git credentials from a workspace snapshot."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import subprocess
import urllib.parse
from typing import Any

from .managed_files import from_slash, open_workspace_path

WORKSPACE_GIT_CREDENTIAL_FILES = [
    ".git-credentials",
    ".netrc",
    "_netrc",
    ".config/gh",
    ".config/glab-cli",
    ".config/tea",
]

GIT_CONFIG_USERINFO_URL = re.compile(r"(?i)\bhttps?://[^/\s@]+@")

workspaceGitCredentialFiles = WORKSPACE_GIT_CREDENTIAL_FILES
gitConfigUserinfoURL = GIT_CONFIG_USERINFO_URL


def strip_url_userinfo(value: str) -> str:
    """Remove userinfo from a URL value, falling back to a scheme-only edit."""
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return GIT_CONFIG_USERINFO_URL.sub(_userinfo_replacement, value)
    if parts.username is None and parts.password is None:
        return GIT_CONFIG_USERINFO_URL.sub(_userinfo_replacement, value)
    host = parts.hostname or ""
    if ":" in host:
        host = "[" + host + "]"
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _userinfo_replacement(match: re.Match[str]) -> str:
    scheme, _, _ = match.group(0).partition("://")
    return scheme + "://"


def cut_last(value: str, sep: str) -> tuple[str, str, bool]:
    index = value.rfind(sep)
    if index < 0:
        return value, "", False
    return value[:index], value[index + len(sep):], True


def _scrub_git_config_entries(
    file_path: str,
    entries: list[tuple[str, str]],
    run_git,
) -> list[str]:
    cleaned: list[str] = []
    removed: set[str] = set()
    for key, value in entries:
        if key == "":
            continue
        lower = key.lower()
        section, _, _ = cut_last(key, ".")
        if lower.startswith("url.") and GIT_CONFIG_USERINFO_URL.search(section):
            if section in removed:
                continue
            removed.add(section)
            _out, err = run_git(file_path, "--remove-section", section)
            if err is None:
                cleaned.append("url.<redacted>")
        elif lower.endswith(".extraheader") and "authorization" in value.lower():
            if key in removed:
                continue
            removed.add(key)
            _out, err = run_git(file_path, "--unset-all", key)
            if err is None:
                cleaned.append(key)
        elif GIT_CONFIG_USERINFO_URL.search(value):
            _out, err = run_git(
                file_path, "--fixed-value", "--replace-all", key, strip_url_userinfo(value), value
            )
            if err is None:
                cleaned.append(key)
    return cleaned


def _scrub_git(config: Any, file_path: str, *args: str) -> tuple[bytes, BaseException | None]:
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_COUNT"] = "0"
    try:
        proc = subprocess.run(
            ["git", "config", "--file", file_path, *args],
            env=env,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return b"", exc
    if proc.returncode != 0:
        return proc.stdout or b"", RuntimeError(f"exit status {proc.returncode}")
    return proc.stdout or b"", None


def _parse_entries(output: bytes) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for raw in output.split(b"\x00"):
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        key, sep, value = text.partition("\n")
        if not sep:
            value = ""
        entries.append((key, value))
    return entries


def scrub_git_config_file(ctx: Any, base: str, file: str) -> list[str]:
    """Remove HTTPS userinfo and authorization headers from one config file."""
    _ = ctx
    try:
        root, rel = open_workspace_path(base, file)
        info = os.lstat(os.path.join(root, rel))
    except (OSError, ValueError, RuntimeError):
        return []
    if not stat.S_ISREG(info.st_mode):
        return []
    config_path = os.path.join(root, rel) if not os.path.isabs(file) else file
    out, err = _scrub_git(ctx, config_path, "--no-includes", "--null", "--list")
    if err is not None:
        return []
    return _scrub_git_config_entries(config_path, _parse_entries(out), lambda path, *args: _scrub_git(ctx, path, *args))


def _remove_within(home: str, name: str) -> bool:
    rel = from_slash(name)
    # Refuse symlinked parents and symlink targets themselves; deletion must
    # stay confined to the home directory.
    components = [part for part in rel.replace("\\", "/").split("/") if part]
    current = home
    for index, part in enumerate(components):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode):
            return False
        if index == len(components) - 1:
            if stat.S_ISDIR(info.st_mode):
                _rmtree_regular(current)
                return True
            try:
                os.unlink(current)
            except OSError:
                return False
            return True
        if not stat.S_ISDIR(info.st_mode):
            return False
    return False


def _rmtree_regular(root: str) -> None:
    for current, dirs, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            path = os.path.join(current, name)
            try:
                if stat.S_ISLNK(os.lstat(path).st_mode):
                    os.unlink(path)
                else:
                    os.unlink(path)
            except OSError:
                pass
        for name in dirs:
            path = os.path.join(current, name)
            try:
                os.rmdir(path)
            except OSError:
                pass
    try:
        os.rmdir(root)
    except OSError:
        pass


def _scrub_workspace_git_secrets_sync(homes: list[str], workspace: str) -> list[str]:
    cleaned: list[str] = []
    for home in homes or []:
        if home is None or not str(home).strip():
            continue
        home = str(home)
        if not os.path.isdir(home):
            continue
        for name in WORKSPACE_GIT_CREDENTIAL_FILES:
            if _remove_within(home, name):
                cleaned.append("HOME/" + name)
        for name in (".gitconfig", ".config/git/config"):
            config_path = os.path.join(home, from_slash(name))
            for key in scrub_git_config_file(None, home, config_path):
                cleaned.append("HOME/" + name + " " + key)
    if workspace and str(workspace).strip():
        for checkout in _workspace_checkouts(workspace):
            checkout_dir = checkout.dir if hasattr(checkout, "dir") else checkout.get("dir", "")
            config = os.path.join(workspace, from_slash(checkout_dir), ".git", "config")
            for key in scrub_git_config_file(None, workspace, config):
                cleaned.append(_posix_join(checkout_dir, ".git/config") + " " + key)
    return cleaned


def _posix_join(base: str, rel: str) -> str:
    if not base:
        return rel
    return base.rstrip("/") + "/" + rel.lstrip("/")


def _workspace_checkouts(workspace: str) -> list[Any]:
    try:
        from hhcortex import gitwork
    except ImportError:
        return []
    try:
        from hhcortex.gitwork.checkouts import Checkout, checkout_directories

        dirs = checkout_directories(workspace, False)
        out: list[Any] = []
        for directory in dirs:
            rel = os.path.relpath(directory, workspace).replace("\\", "/")
            out.append(Checkout(dir=rel))
        return out
    except Exception:
        pass
    try:
        result = gitwork.git_checkouts(workspace)
        return list(result or [])
    except Exception:
        return []


async def scrub_workspace_git_secrets(ctx: Any, homes: list[str], workspace: str) -> list[str]:
    """Scrub Git secrets written by hand during a workspace turn."""
    return await asyncio.wait_for(asyncio.to_thread(_scrub_workspace_git_secrets_sync, homes, workspace), timeout=30.0)


ScrubWorkspaceGitSecrets = scrub_workspace_git_secrets
scrubGitConfigFile = scrub_git_config_file
stripURLUserinfo = strip_url_userinfo
cutLast = cut_last

__all__ = [
    "GIT_CONFIG_USERINFO_URL",
    "WORKSPACE_GIT_CREDENTIAL_FILES",
    "ScrubWorkspaceGitSecrets",
    "cut_last",
    "scrub_git_config_file",
    "scrub_workspace_git_secrets",
    "strip_url_userinfo",
]