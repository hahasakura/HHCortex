"""Workspace checkout metadata and linked worktree validation."""

from __future__ import annotations

import os
import stat as statmod
from dataclasses import dataclass

from .context import Context, as_context
from .util import from_slash, is_local_path

BASELINE_NAME = "agentflow-baseline"
baselineName = BASELINE_NAME
_WORKSPACE_CHECKOUT_ROOT_KEY = "workspace_checkout_root"


class WorkspaceMetadataError(ValueError):
    """Invalid checkout metadata or path outside the workspace."""


@dataclass
class CheckoutMetadata:
    dir: str
    common: str = ""

    @property
    def Dir(self) -> str:
        return self.dir

    @property
    def Common(self) -> str:
        return self.common


class WorkspaceRoot:
    """Minimal root-scoped filesystem view mirroring os.Root."""

    def __init__(self, name: str) -> None:
        self.name = name

    def close(self) -> None:
        return None

    def _path(self, relative: str) -> str:
        normalized = relative.replace("/", os.sep)
        if normalized in ("", "."):
            return self.name
        return os.path.join(self.name, normalized)

    def lstat(self, relative: str) -> os.stat_result:
        return os.lstat(self._path(relative))

    def stat(self, relative: str) -> os.stat_result:
        return os.stat(self._path(relative))

    def isdir(self, relative: str) -> bool:
        try:
            return statmod.S_ISDIR(self.lstat(relative).st_mode)
        except OSError:
            return False

    def isfile(self, relative: str) -> bool:
        try:
            return statmod.S_ISREG(self.lstat(relative).st_mode)
        except OSError:
            return False

    def open_read(self, relative: str):
        return open(self._path(relative), "rb", opener=_no_follow_opener)

    def open_file(self, relative: str, flags: int, mode: int = 0o600):
        path = self._path(relative)
        return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), mode)


def _no_follow_opener(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0))


def with_workspace_checkout_root(ctx: Context | None, workspace: str) -> Context:
    return as_context(ctx).with_value(_WORKSPACE_CHECKOUT_ROOT_KEY, workspace)


WithWorkspaceCheckoutRoot = with_workspace_checkout_root


def open_checkout_workspace(ctx: Context | None, checkout: str) -> tuple[WorkspaceRoot, str]:
    checkout_abs = os.path.abspath(from_slash(checkout))
    workspace = as_context(ctx).get(_WORKSPACE_CHECKOUT_ROOT_KEY)
    if not isinstance(workspace, str) or workspace == "":
        workspace = checkout_abs
    workspace = os.path.abspath(from_slash(workspace))
    try:
        relative = os.path.relpath(checkout_abs, workspace)
    except ValueError:
        raise WorkspaceMetadataError("checkout path is outside the workspace") from None
    if not is_local_path(relative):
        raise WorkspaceMetadataError("checkout path is outside the workspace")
    if not os.path.isdir(workspace):
        raise FileNotFoundError(workspace)
    return WorkspaceRoot(workspace), relative


def linked_worktree_git_args(checkout: str, metadata: CheckoutMetadata) -> list[str]:
    git_dir = os.path.relpath(metadata.dir, start=checkout)
    return [f"--git-dir={git_dir}", "--work-tree=."]


def _norm(value: str) -> str:
    return os.path.normpath(value.replace("/", os.sep))


def workspace_checkout_metadata(workspace: WorkspaceRoot, checkout: str) -> CheckoutMetadata:
    git_file = os.path.join(checkout, ".git")
    try:
        info = workspace.lstat(git_file)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise WorkspaceMetadataError(str(exc)) from exc
    if statmod.S_ISDIR(info.st_mode):
        return CheckoutMetadata(dir=git_file)
    if not statmod.S_ISREG(info.st_mode):
        raise WorkspaceMetadataError("invalid checkout Git metadata")
    directory = recorded_workspace_path(workspace, git_file, "gitdir:")
    worktrees = os.path.dirname(directory)
    common = os.path.dirname(worktrees)
    if directory == worktrees or os.path.basename(worktrees) != "worktrees" or os.path.basename(common) != ".git":
        raise WorkspaceMetadataError("invalid linked worktree metadata directory")
    real_workspace_directory(workspace, directory)
    real_workspace_directory(workspace, checkout)
    registered = recorded_workspace_path(workspace, os.path.join(directory, "gitdir"), "")
    if _norm(registered) != _norm(git_file):
        raise WorkspaceMetadataError("linked worktree registration does not match checkout")
    recorded_common = recorded_workspace_path(workspace, os.path.join(directory, "commondir"), "")
    if _norm(recorded_common) != _norm(common):
        raise WorkspaceMetadataError("linked worktree common directory does not match registration")
    return CheckoutMetadata(dir=directory, common=common)


def recorded_workspace_path(workspace: WorkspaceRoot, record: str, prefix: str) -> str:
    raw = read_metadata_file(workspace, record, 8192)
    trimmed = raw.strip()
    if not trimmed.startswith(prefix):
        raise WorkspaceMetadataError("invalid Git path record")
    value = trimmed[len(prefix) :].strip()
    if value == "" or any(ch in value for ch in "\x00\r\n"):
        raise WorkspaceMetadataError("invalid Git path record")
    if os.path.isabs(value):
        roots = [workspace.name, "/workspace"]
        canonical = os.path.realpath(workspace.name)
        if canonical != workspace.name:
            roots.append(canonical)
        for root in roots:
            try:
                relative = os.path.relpath(value, root)
            except ValueError:
                continue
            if is_local_path(relative):
                return relative
        raise WorkspaceMetadataError("Git metadata is outside the workspace")
    record_dir = os.path.dirname(record)
    relative = os.path.normpath(os.path.join(record_dir, from_slash(value)))
    if not is_local_path(relative):
        raise WorkspaceMetadataError("Git metadata is outside the workspace")
    return relative


def real_workspace_directory(workspace: WorkspaceRoot, path: str) -> None:
    current = path
    if current in ("", os.curdir):
        return
    if not is_local_path(current):
        raise WorkspaceMetadataError("Git metadata is outside the workspace")
    while current not in (".", ""):
        try:
            info = workspace.lstat(current)
        except OSError as exc:
            raise WorkspaceMetadataError("Git metadata path is not a directory") from exc
        if not statmod.S_ISDIR(info.st_mode):
            raise WorkspaceMetadataError("Git metadata path is not a directory")
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent


def read_metadata_file(workspace: WorkspaceRoot, path: str, limit: int) -> str:
    try:
        info = workspace.lstat(path)
    except FileNotFoundError:
        raise
    if not statmod.S_ISREG(info.st_mode):
        raise WorkspaceMetadataError("invalid Git metadata file")
    if info.st_size > limit:
        raise WorkspaceMetadataError("invalid Git metadata file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = workspace.open_file(path, flags, 0)
    except OSError as exc:
        if isinstance(exc, PermissionError):
            raise WorkspaceMetadataError("invalid Git metadata file") from exc
        raise
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise WorkspaceMetadataError("invalid Git metadata file")
    return data.decode("utf-8", errors="replace")


def validate_checkout_metadata_paths(workspace: WorkspaceRoot, metadata: CheckoutMetadata) -> None:
    real_workspace_directory(workspace, metadata.dir)
    if metadata.common:
        real_workspace_directory(workspace, metadata.common)
