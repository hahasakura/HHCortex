"""Codex SOP trust helpers."""

from __future__ import annotations

import json
import os
import stat
from typing import Any

from hhcortex.gofmt import go_quote

from .codex_sop_profile import (
    CodexSOPError,
    merge_codex_toml_tables,
    read_codex_profile_toml,
)
from .managed_files import (
    is_local_path,
    open_workspace_path,
    write_managed_file,
)
from .workspace_locks import lock_workspace

CODEX_TRUST_MAX_FILE_SIZE = 64 << 10
_ASCII_WHITESPACE = b" \t\n\r\v\f"


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if value is None:
        return "null"
    return "object"


def codex_project_trust_target(cwd: str, raw: Any) -> str:
    """Read Codex's persisted layers before saving trust."""
    if raw is None:
        raise CodexSOPError(
            "read Codex trust configuration: unexpected end of JSON input"
        )
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise CodexSOPError(f"read Codex trust configuration: {exc}") from exc
    else:
        parsed = raw
    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise CodexSOPError(
            "read Codex trust configuration: json: cannot unmarshal "
            + _type_name(parsed)
            + " into Go value of type struct"
        )
    layers_raw = parsed.get("layers")
    if layers_raw is None:
        raise CodexSOPError(
            "Codex did not return the saved config layers needed for --trust"
        )
    if not isinstance(layers_raw, list):
        raise CodexSOPError(
            "read Codex trust configuration: json: cannot unmarshal "
            + _type_name(layers_raw)
            + " into Go struct field .layers of type []struct"
        )
    layers: list[dict[str, Any]] = []
    for entry in layers_raw:
        if not isinstance(entry, dict):
            raise CodexSOPError(
                "read Codex trust configuration: json: cannot unmarshal "
                + _type_name(entry)
                + " into Go struct field .layers of type struct"
            )
        layers.append(entry)
    cwd = os.path.normpath(cwd)
    markers = [".git"]
    # Discovery happens before Codex loads project-local config. Session
    # flags may specify markers while trust decisions must come from disk.
    for layer in layers:
        name = layer.get("name") if isinstance(layer.get("name"), dict) else {}
        config = layer.get("config") if isinstance(layer.get("config"), dict) else {}
        name_type = name.get("type") if isinstance(name.get("type"), str) else ""
        disabled = (
            layer.get("disabledReason")
            if isinstance(layer.get("disabledReason"), str)
            else ""
        )
        root_markers = config.get("project_root_markers")
        if name_type != "project" and disabled == "" and isinstance(root_markers, list):
            markers = [marker for marker in root_markers if isinstance(marker, str)]
            break
    project, repository = codex_trust_roots(cwd, markers)
    for dir_path in (cwd, project, repository):
        # Codex checks the canonical key before the original spelling.
        # Within each key, config/read orders layers from highest to lowest.
        for key in codex_trust_keys(dir_path):
            for layer in layers:
                name = layer.get("name") if isinstance(layer.get("name"), dict) else {}
                name_type = name.get("type") if isinstance(name.get("type"), str) else ""
                disabled = (
                    layer.get("disabledReason")
                    if isinstance(layer.get("disabledReason"), str)
                    else ""
                )
                if name_type in ("sessionFlags", "project") or disabled != "":
                    continue
                config = (
                    layer.get("config") if isinstance(layer.get("config"), dict) else {}
                )
                projects = config.get("projects")
                entry = None
                if isinstance(projects, dict):
                    entry = projects.get(key)
                level = ""
                if isinstance(entry, dict):
                    raw_level = entry.get("trust_level")
                    if isinstance(raw_level, str):
                        level = raw_level
                if level == "untrusted":
                    raise CodexSOPError(
                        f"Codex project {go_quote(key)} is marked as untrusted"
                    )
                if level == "trusted":
                    return ""
    return repository


def codex_trust_path(path: str) -> str:
    if path != "" and os.path.exists(path):
        return os.path.realpath(path)
    return os.path.normpath(path)


def codex_trust_keys(path: str) -> list[str]:
    canonical = codex_trust_path(path)
    if canonical != path:
        return [canonical, path]
    return [path]


def codex_trust_marker(dir_path: str, marker: str) -> os.stat_result | None:
    if not is_local_path(marker):
        return None
    path = os.path.join(dir_path, marker)
    try:
        info = os.stat(path)
    except OSError:
        return None
    if marker == ".git" and stat.S_ISDIR(info.st_mode):
        try:
            os.stat(os.path.join(path, "HEAD"))
        except OSError:
            return None
    return info


def codex_trust_roots(cwd: str, markers: list[str]) -> tuple[str, str]:
    """Find the project root and repository root walking up from cwd."""
    project = ""
    repository = ""
    found_git = False
    dir_path = cwd
    while True:
        git = codex_trust_marker(dir_path, ".git")
        if project == "":
            for marker in markers:
                info = git
                if marker != ".git":
                    info = codex_trust_marker(dir_path, marker)
                if info is not None:
                    project = dir_path
                    break
        if not found_git and git is not None:
            found_git = True
            if stat.S_ISDIR(git.st_mode):
                repository = dir_path
            elif stat.S_ISREG(git.st_mode):
                repository = codex_linked_worktree_root(dir_path)
        parent = os.path.dirname(dir_path)
        if (project != "" and found_git) or dir_path == parent:
            break
        dir_path = parent
    if project == "":
        project = cwd
    if repository == "":
        repository = project
    return project, repository


def _eval_symlinks(path: str) -> str:
    if not os.path.lexists(path):
        raise FileNotFoundError(path)
    resolved = os.path.realpath(path)
    if not os.path.exists(resolved):
        raise FileNotFoundError(path)
    return resolved


def codex_linked_worktree_root(checkout: str) -> str:
    """A linked checkout inherits the main checkout's trust decision."""
    git_dir = read_codex_git_path(os.path.join(checkout, ".git"), "gitdir:")
    if git_dir == "":
        return ""
    try:
        info = os.lstat(git_dir)
    except OSError:
        return ""
    if not stat.S_ISDIR(info.st_mode):
        return ""
    try:
        canonical_dir = _eval_symlinks(git_dir)
    except OSError:
        return ""
    worktrees = os.path.dirname(canonical_dir)
    if os.path.basename(worktrees) != "worktrees":
        return ""
    registered = read_codex_git_path(os.path.join(canonical_dir, "gitdir"), "")
    common = read_codex_git_path(os.path.join(canonical_dir, "commondir"), "")
    if (
        os.path.basename(registered) != ".git"
        or codex_trust_path(os.path.dirname(registered)) != codex_trust_path(checkout)
        or common == ""
        or codex_trust_path(common) != os.path.dirname(worktrees)
    ):
        return ""
    main = os.path.dirname(os.path.dirname(os.path.dirname(git_dir)))
    main_git = os.path.join(main, ".git")
    try:
        main_info = os.stat(main_git)
    except OSError:
        main_info = None
    if main_info is None or not stat.S_ISDIR(main_info.st_mode):
        main_git = read_codex_git_path(main_git, "gitdir:")
    if main_git == "" or codex_trust_path(main_git) != os.path.dirname(worktrees):
        return ""
    return main


def read_codex_git_path(path: str, prefix: str) -> str:
    max_file_size = CODEX_TRUST_MAX_FILE_SIZE
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_file_size:
            return ""
        chunks = []
        remaining = max_file_size + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return ""
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(data) > max_file_size:
        return ""
    trimmed = data.strip(_ASCII_WHITESPACE)
    prefix_bytes = prefix.encode("utf-8")
    if not trimmed.startswith(prefix_bytes):
        return ""
    value_bytes = trimmed[len(prefix_bytes) :].strip(_ASCII_WHITESPACE)
    if value_bytes == b"":
        return ""
    value = value_bytes.decode("utf-8", errors="replace")
    from .codex_sop import codex_sop_path

    return codex_sop_path(os.path.dirname(path), value)


def save_codex_project_trust(
    workspace: str, home_path: str, filename: str, target: str
) -> None:
    path = os.path.join(home_path, filename)
    unlock = lock_workspace(path)
    try:
        try:
            base, rel = open_workspace_path(workspace, home_path)
        except (ValueError, OSError) as exc:
            raise CodexSOPError(str(exc)) from exc
        home_dir = os.path.join(base, rel)
        if not os.path.isdir(home_dir):
            raise CodexSOPError(f"open {home_path}: not a directory")
        cfg = read_codex_profile_toml(home_dir, filename)
        if cfg is None:
            cfg = {}
        projects = cfg.get("projects")
        if not isinstance(projects, dict):
            projects = {}
            cfg["projects"] = projects
        keys = codex_trust_keys(target)
        for key in keys:
            project = projects.get(key)
            if isinstance(project, dict) and project.get("trust_level") == "untrusted":
                raise CodexSOPError(
                    f"Codex project {go_quote(key)} is marked as untrusted"
                )
        merge_codex_toml_tables(
            projects, {keys[0]: {"trust_level": "trusted"}}
        )
        from .codex_sop_profile import marshal_codex_toml

        try:
            data = marshal_codex_toml(cfg)
        except CodexSOPError as exc:
            raise CodexSOPError(f"encode Codex project trust: {exc}") from exc
        write_managed_file(workspace, path, data, 0o600)
    finally:
        unlock()


__all__ = [
    "codex_linked_worktree_root",
    "codex_project_trust_target",
    "codex_trust_keys",
    "codex_trust_marker",
    "codex_trust_path",
    "codex_trust_roots",
    "read_codex_git_path",
    "save_codex_project_trust",
]