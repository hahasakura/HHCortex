"""Clarification source listing/reading tools."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from typing import Any

from . import gin_helpers as gh

AGENT_TOOL_CLARIFY = "clarify"
ERR_AGENT_TOOL_FORBIDDEN = "该工具不在当前场景的允许列表中"

CLARIFY_SOURCE_SCAN_LIMIT = 4096
CLARIFY_SOURCE_PAGE_SIZE = 200
CLARIFY_SOURCE_READ_LIMIT = 16 << 10
CLARIFY_SOURCE_MAX_OFFSET = 4 << 20
CLARIFY_SOURCE_MAX_UTF8_CHAR = 4


@dataclass
class AgentToolDescriptor:
    name: str = ""
    kind: str = ""
    description: str = ""
    input_schema: Any = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "description": self.description,
            "inputSchema": _schema_value(self.input_schema),
        }

    def __getitem__(self, key: str) -> Any:
        wire = self.to_wire()
        if key in wire:
            return wire[key]
        raise KeyError(key)


def _schema_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


_CLARIFY_LIST_FILES_SCHEMA = (
    '{"type":"object","properties":{"repository":{"type":"string"},"path":{"type":"string"},'
    '"offset":{"type":"integer","minimum":0}}}'
)
_CLARIFY_READ_FILE_SCHEMA = (
    '{"type":"object","required":["repository","path"],"properties":{"repository":{"type":"string"},'
    '"path":{"type":"string"},"offset":{"type":"integer","minimum":0}}}'
)

CLARIFY_SOURCE_TOOLS = [
    AgentToolDescriptor(
        name="clarify_list_files",
        kind="clarify-source",
        description=(
            "List available repositories, or list one directory in a repository. "
            "Use offset to page through long directories."
        ),
        input_schema=_CLARIFY_LIST_FILES_SCHEMA,
    ),
    AgentToolDescriptor(
        name="clarify_read_file",
        kind="clarify-source",
        description=(
            "Read a text file from this turn's analysis checkout. "
            "Use the returned nextOffset (byte offset) to continue."
        ),
        input_schema=_CLARIFY_READ_FILE_SCHEMA,
    ),
]


def workspace_path_sensitive(rel: str) -> bool:
    normalized = str(rel or "").replace("\\", "/").lower()
    parts = normalized.split("/")
    for index, part in enumerate(parts):
        if part in (".git", ".agentflow", ".ssh", ".gnupg", ".netrc", ".npmrc", "id_rsa", "id_ed25519"):
            return True
        if part in ("private-home", "runtime") and index > 0 and parts[index - 1] == ".agentflow":
            return True
        if part == ".env" or (part.startswith(".env.") and not part.endswith(".example")):
            return True
    return False


def workspace_tree_skipped(name: str, is_dir: bool) -> bool:
    if workspace_path_sensitive(name):
        return True
    if not is_dir:
        return False
    return name.lower() in (".agentflow", "node_modules", ".cache", "vendor")


def _valid_path(path: str) -> bool:
    if path == "":
        return False
    if path == ".":
        return True
    if path.startswith("/") or "\\" in path:
        return False
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return False
    return True


def _root_dir(root: Any) -> str:
    if isinstance(root, (str, os.PathLike)):
        return os.fspath(root)
    name = getattr(root, "name", "") or getattr(root, "path", "")
    return str(name or "")


def _join_component(base: str, part: str) -> str:
    if part == ".":
        return base
    return os.path.join(base, part)


def clarify_source_path_allowed(root: Any, path: str, directory: bool) -> bool:
    if not _valid_path(path) or workspace_path_sensitive(path):
        return False
    base = _root_dir(root)
    component = base
    parts = path.split("/")
    for index, part in enumerate(parts):
        component = _join_component(component, part) if not base else os.path.join(component, part)
        try:
            info = os.lstat(component)
        except OSError:
            return False
        if directory or index < len(parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                return False
        elif not stat.S_ISREG(info.st_mode):
            return False
    return True


def _parse_offset(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise ValueError("invalid offset")
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as exc:
            raise ValueError("invalid offset") from exc
    int64_fn = getattr(value, "Int64", None)
    if callable(int64_fn):
        try:
            return int(int64_fn())
        except Exception as exc:
            raise ValueError("invalid offset") from exc
    return 0


def _list_clarify_source(directory: str, offset: int) -> str:
    if offset >= CLARIFY_SOURCE_SCAN_LIMIT:
        raise ValueError("directory listing limit reached")
    entries: list[tuple[str, bool, bool]] = []
    try:
        with os.scandir(directory) as it:
            for index, entry in enumerate(it):
                if index >= CLARIFY_SOURCE_SCAN_LIMIT:
                    break
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    is_regular = entry.is_file(follow_symlinks=False)
                    is_symlink = entry.is_symlink()
                except OSError:
                    continue
                if is_symlink:
                    # DirEntry.Type() exposes the link type, neither regular nor dir.
                    is_regular = False
                    is_dir = False
                entries.append((entry.name, is_dir, is_regular))
    except OSError as exc:
        raise ValueError("cannot list analysis directory") from exc
    names: list[str] = []
    for name, is_dir, is_regular in entries:
        if workspace_tree_skipped(name, is_dir) or (not is_dir and not is_regular):
            continue
        names.append(name + "/" if is_dir else name)
    names.sort()
    offset = min(offset, len(names))
    end = min(offset + CLARIFY_SOURCE_PAGE_SIZE, len(names))
    page: dict[str, Any] = {"entries": names[offset:end]}
    if end < len(names):
        page["nextOffset"] = end
    if len(entries) >= CLARIFY_SOURCE_SCAN_LIMIT:
        page["truncated"] = True
    return gh.go_json_marshal(page)


def read_clarify_source(session: Any, tool: str, args: dict[str, Any] | None) -> str:
    """Run one clarify source tool call; raises ValueError with the error text."""
    args = args or {}
    if getattr(session, "mode", "") != AGENT_TOOL_CLARIFY:
        raise ValueError(ERR_AGENT_TOOL_FORBIDDEN)
    repository = args.get("repository") if isinstance(args.get("repository"), str) else ""
    mu = getattr(session, "mu", None)
    if mu is not None and hasattr(mu, "__enter__"):
        with mu:
            repos = dict(getattr(session, "clarify_repos", None) or {})
    else:
        repos = dict(getattr(session, "clarify_repos", None) or {})
    if repository == "" and tool == "clarify_list_files":
        return gh.go_json_marshal(sorted(repos.keys()))
    if repository not in repos:
        raise ValueError("repository is not in the analysis scope")
    directory = str(repos[repository] or "")
    path = args.get("path") if isinstance(args.get("path"), str) else ""
    if path == "":
        path = "."
    if not os.path.isdir(directory):
        raise ValueError("analysis repository unavailable")
    is_list = tool == "clarify_list_files"
    if not clarify_source_path_allowed(directory, path, is_list):
        raise ValueError("path is not available in the analysis checkout")
    target = os.path.join(directory, path) if path != "." else directory
    try:
        if is_list:
            if not os.path.isdir(target):
                raise NotADirectoryError(target)
        else:
            if not os.path.isfile(target):
                raise FileNotFoundError(target)
    except OSError as exc:
        raise ValueError("cannot open analysis path") from exc
    offset = _parse_offset(args.get("offset"))
    if offset < 0 or offset > CLARIFY_SOURCE_MAX_OFFSET:
        raise ValueError("invalid offset")
    if is_list:
        return _list_clarify_source(target, offset)
    try:
        with open(target, "rb") as fh:
            fh.seek(offset)
            body = fh.read(CLARIFY_SOURCE_READ_LIMIT + CLARIFY_SOURCE_MAX_UTF8_CHAR)
    except OSError as exc:
        if exc.errno == 22 or "seek" in str(exc).lower():
            raise ValueError("cannot seek analysis file") from exc
        raise ValueError("cannot seek analysis file") from exc
    if b"\x00" in body:
        raise ValueError("analysis file must be readable text")
    result: dict[str, Any] = {}
    if len(body) > CLARIFY_SOURCE_READ_LIMIT:
        end = CLARIFY_SOURCE_READ_LIMIT
        while end < len(body) and (body[end] & 0xC0) == 0x80:
            end += 1
        result["nextOffset"] = offset + end
        result["text"] = body[:end].decode("utf-8", errors="replace")
    else:
        result["text"] = body.decode("utf-8", errors="replace")
    return gh.go_json_marshal(result)


clarifySourceTools = CLARIFY_SOURCE_TOOLS
readClarifySource = read_clarify_source
clarifySourcePathAllowed = clarify_source_path_allowed
listClarifySource = _list_clarify_source


def register_routes(server: Any) -> None:
    return


__all__ = [
    "AGENT_TOOL_CLARIFY",
    "CLARIFY_SOURCE_READ_LIMIT",
    "CLARIFY_SOURCE_SCAN_LIMIT",
    "CLARIFY_SOURCE_TOOLS",
    "ERR_AGENT_TOOL_FORBIDDEN",
    "AgentToolDescriptor",
    "clarify_source_path_allowed",
    "read_clarify_source",
    "register_routes",
    "workspace_path_sensitive",
    "workspace_tree_skipped",
]