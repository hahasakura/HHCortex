"""Run workspace browsing endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import urllib.parse
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .run_access import RunAccessMixin
from .run_workspace_edit import runner_workspace_run_id, workspace_run_ident
from .runs_helpers import (
    call_engine,
    path_param,
    route_template,
    run_is_workspace,
    sorted_map,
    subrepo,
    wire_time,
)

WORKSPACE_TREE_LIMIT = 50000
WORKSPACE_FILE_LIMIT = 1024 * 1024
WORKSPACE_LOG_LIMIT = 80
WORKSPACE_GIT_UNAVAILABLE_WARNING = "当前无法读取 Git 变更和历史，工作区文件仍可浏览。"
WORKSPACE_UNBOUND_SEARCH_LIMIT = 100
WORKSPACE_SEARCH_FILE_LIMIT = 256 * 1024
WORKSPACE_SEARCH_TOTAL_LIMIT = 20 * 1024 * 1024


def _op_const(name: str, fallback: str) -> str:
    try:
        from hhcortex.domain import constants

        return str(getattr(constants, name, fallback))
    except Exception:
        return fallback


def _workspace_op(name: str, fallback: str) -> str:
    return _op_const("RunnerWorkspaceOperation" + name, fallback)


def _platform_runner_name() -> str:
    try:
        from hhcortex.domain.constants import PlatformRunnerName

        return PlatformRunnerName
    except Exception:
        return "平台执行机器（云端）"


def _now_utc() -> Any:
    import datetime as dt

    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


# -- wire shapes -------------------------------------------------------------


def _repo_contexts(run: Any) -> list[Any]:
    try:
        from hhcortex.domain.run import run_repository_contexts

        return list(run_repository_contexts(run))
    except Exception:
        repos = getattr(run, "repositories", None) or []
        if repos:
            return list(repos)
        repository = getattr(run, "repository", None)
        if repository is not None and (getattr(repository, "repository_id", "") or ""):
            return [repository]
        return []


def _base_branch_name(rc: Any) -> str:
    branch = str(getattr(rc, "base_branch", "") or "").strip()
    if branch:
        return branch
    return str(getattr(rc, "default_branch", "") or "").strip()


def clone_url_without_credentials(raw: str) -> str:
    raw = (raw or "").strip()
    if "://" not in raw:
        return raw
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return ""
    if parsed.username is not None or parsed.password is not None:
        if parsed.scheme == "ssh":
            host = parsed.hostname or ""
            netloc = f"{parsed.username}@{host}" if parsed.username else host
        else:
            host = parsed.hostname or ""
            netloc = host
        if parsed.port is not None:
            netloc += f":{parsed.port}"
        parsed = parsed._replace(netloc=netloc)
    return urllib.parse.urlunsplit(parsed)


def workspace_repository_details(run: Any) -> list[dict[str, Any]]:
    details: list[dict[str, Any]] = []
    for rc in _repo_contexts(run):
        item: dict[str, Any] = {"name": getattr(rc, "name", "")}
        clone_url = clone_url_without_credentials(getattr(rc, "clone_url", "") or "")
        if clone_url:
            item["cloneUrl"] = clone_url
        base_branch = _base_branch_name(rc)
        if base_branch:
            item["baseBranch"] = base_branch
        work_branch = str(getattr(rc, "work_branch", "") or "")
        if work_branch:
            item["workBranch"] = work_branch
        details.append(item)
    return details


def workspace_unavailable_payload(run: Any, reason: str) -> dict[str, Any]:
    return sorted_map(
        {
            "available": False,
            "readOnly": True,
            "reason": reason,
            "runStatus": getattr(run, "status", ""),
            "repositoryDetails": workspace_repository_details(run),
        }
    )


# -- path safety and filesystem helpers -------------------------------------


def workspace_path_sensitive(rel: str) -> bool:
    parts = (rel or "").replace("\\", "/").lower().split("/")
    for i, part in enumerate(parts):
        if part in (
            ".git",
            ".agentflow",
            ".ssh",
            ".gnupg",
            ".netrc",
            ".npmrc",
            "id_rsa",
            "id_ed25519",
        ):
            return True
        if part in ("private-home", "runtime") and i > 0 and parts[i - 1] == ".agentflow":
            return True
        if part == ".env" or (part.startswith(".env.") and not part.endswith(".example")):
            return True
    return False


def workspace_logical_path(raw: str) -> tuple[str, Exception | None]:
    raw = (raw or "").strip()
    if "\x00" in raw or os.path.isabs(raw) or raw.startswith(("/", "\\")):
        return "", ValueError("invalid workspace path")
    rel = os.path.normpath(raw.replace("/", os.sep))
    if rel == ".":
        rel = ""
    if rel == ".." or rel.startswith(".." + os.sep) or workspace_path_sensitive(rel.replace(os.sep, "/")):
        return "", ValueError("workspace path is not accessible")
    return rel.replace(os.sep, "/"), None


def resolve_workspace_path(root: str, raw: str, want_dir: bool) -> tuple[str, str, Exception | None]:
    raw = (raw or "").strip()
    if "\x00" in raw or os.path.isabs(raw) or raw.startswith(("/", "\\")):
        return "", "", ValueError("invalid workspace path")
    rel = os.path.normpath(raw.replace("/", os.sep))
    if rel == ".":
        rel = ""
    if rel == ".." or rel.startswith(".." + os.sep) or workspace_path_sensitive(rel.replace(os.sep, "/")):
        return "", "", ValueError("workspace path is not accessible")
    target = os.path.join(root, rel)
    try:
        info = os.lstat(target)
    except OSError as exc:
        return "", "", exc
    if stat.S_ISLNK(info.st_mode):
        return "", "", ValueError("symbolic links are not accessible")
    if want_dir and not stat.S_ISDIR(info.st_mode):
        return "", "", ValueError("workspace path is not a directory")
    if not want_dir and not stat.S_ISREG(info.st_mode):
        return "", "", ValueError("workspace path is not a regular file")
    try:
        resolved_root = os.path.realpath(root)
        resolved_target = os.path.realpath(target)
    except OSError as exc:
        return "", "", exc
    contained = os.path.relpath(resolved_target, resolved_root)
    if contained == ".." or contained.startswith(".." + os.sep):
        return "", "", ValueError("workspace path escapes its root")
    return target, rel.replace(os.sep, "/"), None


def workspace_tree_skipped(rel: str, name: str, is_dir: bool) -> bool:
    if workspace_path_sensitive(rel):
        return True
    if not is_dir:
        return False
    return name.lower() in (".agentflow", "node_modules", ".cache", "vendor")


def _entry_wire(path: str, name: str, kind: str, size: int, modified: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"path": path, "name": name, "type": kind}
    if size:
        item["size"] = size
    item["modifiedAt"] = wire_time(modified)
    return item


def prune_empty_workspace_dirs(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    visible_parents: set[str] = set()
    for entry in entries:
        if entry.get("type") != "file":
            continue
        parent = os.path.dirname(str(entry.get("path") or "")).replace("\\", "/")
        while parent not in ("", "."):
            visible_parents.add(parent)
            parent = os.path.dirname(parent).replace("\\", "/")
    out: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("type") == "directory" and entry.get("path") not in visible_parents:
            continue
        out.append(entry)
    return out


def read_workspace_tree(root: str, raw: str) -> tuple[list[dict[str, Any]], bool, Exception | None]:
    start, _rel, error = resolve_workspace_path(root, raw, True)
    if error is not None:
        return [], False, error
    entries: list[dict[str, Any]] = []
    truncated = False

    def _walk_err(exc: OSError) -> None:
        return None

    for dirpath, dirnames, filenames in os.walk(start, topdown=True, onerror=_walk_err):
        dirnames.sort()
        filenames.sort()
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        kept_dirs: list[str] = []
        for name in dirnames:
            rel = (rel_dir + "/" + name).strip("/")
            full = os.path.join(dirpath, name)
            try:
                if stat.S_ISLNK(os.lstat(full).st_mode):
                    continue
            except OSError:
                continue
            if workspace_tree_skipped(rel, name, True):
                continue
            kept_dirs.append(name)
            if len(entries) >= WORKSPACE_TREE_LIMIT:
                truncated = True
                break
            try:
                info = os.lstat(full)
            except OSError:
                continue
            entries.append(_entry_wire(rel, name, "directory", 0, info.st_mtime))
        dirnames[:] = kept_dirs
        if truncated:
            break
        for name in filenames:
            rel = (rel_dir + "/" + name).strip("/")
            full = os.path.join(dirpath, name)
            try:
                info = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if workspace_tree_skipped(rel, name, False):
                continue
            if len(entries) >= WORKSPACE_TREE_LIMIT:
                truncated = True
                break
            entries.append(_entry_wire(rel, name, "file", int(info.st_size), info.st_mtime))
        if truncated:
            break
    entries = prune_empty_workspace_dirs(entries)
    entries.sort(key=lambda item: item["path"])
    return entries, truncated, None


def read_workspace_file(root: str, raw: str) -> tuple[str, int, Exception | None]:
    _target, _rel, error = resolve_workspace_path(root, raw, False)
    if error is not None:
        return "", 0, error
    try:
        info = os.lstat(os.path.join(root, raw.replace("/", os.sep)))
    except OSError as exc:
        return "", 0, exc
    size = int(info.st_size)
    if not stat.S_ISREG(info.st_mode):
        return "", 0, ValueError("workspace path is not a regular file")
    if size > WORKSPACE_FILE_LIMIT:
        return "", size, ValueError("file exceeds the 1 MiB preview limit")
    try:
        with open(os.path.join(root, raw.replace("/", os.sep)), "rb") as handle:
            body = handle.read(WORKSPACE_FILE_LIMIT + 1)
    except OSError as exc:
        return "", 0, exc
    if len(body) > WORKSPACE_FILE_LIMIT:
        return "", size, ValueError("file exceeds the 1 MiB preview limit")
    if b"\x00" in body:
        return "", size, ValueError("binary files cannot be previewed")
    return body.decode("utf-8", errors="replace"), size, None


def workspace_git_repository_name(label: str) -> str:
    label = (label or "").strip()
    if label == "" or label == ".":
        return "workspace"
    return label


def workspace_git_repository_query(name: str) -> str:
    name = (name or "").strip()
    if name in ("", ".", "workspace"):
        return ""
    return name


def workspace_repository_roots(root: str, run: Any) -> list[tuple[str, str]]:
    repositories = _repo_contexts(run)
    if not repositories:
        return [(root, "")]
    result: list[tuple[str, str]] = []
    for repository in repositories:
        directory = os.path.normpath(
            str(getattr(repository, "workspace_dir", "") or "").replace("/", os.sep)
        )
        if directory == ".":
            directory = ""
        if directory == ".." or directory.startswith(".." + os.sep):
            continue
        result.append((os.path.join(root, directory), directory.replace(os.sep, "/")))
    return result


def collect_workspace_git_repositories(root: str, run: Any) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    for path, label in workspace_repository_roots(root, run):
        if not os.path.exists(os.path.join(path, ".git")):
            continue
        name = workspace_git_repository_name(label)
        if name in seen:
            continue
        seen.add(name)
        names.append(name)
    return names


def find_workspace_repository(root: str, run: Any, name: str) -> tuple[str, str, bool]:
    name = workspace_git_repository_query(name)
    roots = workspace_repository_roots(root, run)
    if name == "":
        for path, label in roots:
            if label == "":
                return path, label, True
        if len(roots) == 1:
            return roots[0][0], roots[0][1], True
        return "", "", False
    for path, label in roots:
        if label == name:
            return path, label, True
    return "", "", False


def safe_git_object_id(raw: str) -> tuple[str, bool]:
    raw = (raw or "").strip()
    if len(raw) < 7 or len(raw) > 64:
        return "", False
    for char in raw:
        if char in "0123456789abcdefABCDEF":
            continue
        return "", False
    return raw, True


def _git_module() -> Any:
    try:
        from hhcortex.gitwork import workspace_exec

        return workspace_exec
    except Exception:
        return None


async def _read_git(ctx: Any, directory: str, *args: str) -> bytes:
    module = _git_module()
    fn = getattr(module, "read_workspace_git", None) if module is not None else None
    if not callable(fn):
        raise TypeError("git workspace reader is not available")
    value = await gh.await_maybe(fn(ctx, directory, *args))
    if isinstance(value, str):
        return value.encode("utf-8")
    return bytes(value or b"")


async def collect_workspace_changes(ctx: Any, root: str, run: Any) -> tuple[list[dict[str, Any]], str]:
    changes: list[dict[str, Any]] = []
    for path, label in workspace_repository_roots(root, run):
        if not os.path.exists(os.path.join(path, ".git")):
            continue
        try:
            out = await asyncio.wait_for(
                _read_git(ctx, path, "status", "--porcelain=v1", "-z", "--untracked-files=all"),
                timeout=4.0,
            )
        except Exception:
            return changes, "Git 状态读取失败"
        items = out.split(b"\x00")
        i = 0
        while i < len(items):
            item = items[i]
            if len(item) < 4:
                i += 1
                continue
            rel_path = item[3:].decode("utf-8", errors="replace")
            full = os.path.join(label, rel_path).replace("\\", "/")
            if workspace_path_sensitive(full):
                i += 1
                continue
            index_state = chr(item[0])
            worktree_state = chr(item[1])
            change: dict[str, Any] = {"path": full}
            repo_name = workspace_git_repository_name(label)
            if repo_name:
                change["repository"] = repo_name
            change["index"] = index_state
            change["worktree"] = worktree_state
            changes.append(change)
            if item[0] in (ord("R"), ord("C")) or item[1] in (ord("R"), ord("C")):
                i += 1
            i += 1
    changes.sort(key=lambda item: item["path"])
    return changes, ""


async def read_workspace_diff(ctx: Any, root: str, run: Any, raw: str) -> tuple[str, bool, Exception | None]:
    raw = (raw or "").strip()
    if raw != "":
        _target, _rel, error = resolve_workspace_path(root, raw, False)
        if error is not None:
            return "", False, error
    combined = bytearray()
    for path, label in workspace_repository_roots(root, run):
        if not os.path.exists(os.path.join(path, ".git")):
            continue
        rel = raw
        if label != "":
            prefix = label.rstrip("/") + "/"
            if raw != "" and not raw.startswith(prefix):
                continue
            rel = raw[len(prefix):]
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "HEAD", "--"]
        if rel != "":
            args.append(rel)
        try:
            out = await asyncio.wait_for(_read_git(ctx, path, *args), timeout=5.0)
        except Exception as exc:
            return "", False, RuntimeError(f"read git diff: {exc}")
        combined.extend(out)
        if len(combined) > WORKSPACE_FILE_LIMIT:
            return bytes(combined[:WORKSPACE_FILE_LIMIT]).decode("utf-8", errors="replace"), True, None
    return combined.decode("utf-8", errors="replace"), False, None


async def read_workspace_base_file(ctx: Any, root: str, run: Any, raw: str) -> tuple[str, bool, Exception | None]:
    _target, workspace_rel, error = resolve_workspace_path(root, raw, False)
    if error is not None:
        return "", False, error
    for path, label in workspace_repository_roots(root, run):
        rel = workspace_rel
        if label != "":
            prefix = label.rstrip("/") + "/"
            if not workspace_rel.startswith(prefix):
                continue
            rel = workspace_rel[len(prefix):]
        if not os.path.exists(os.path.join(path, ".git")):
            continue
        try:
            await asyncio.wait_for(_read_git(ctx, path, "cat-file", "-e", f"HEAD:{rel}"), timeout=5.0)
        except Exception:
            return "", False, None
        try:
            out = await asyncio.wait_for(_read_git(ctx, path, "show", f"HEAD:{rel}"), timeout=5.0)
        except Exception as exc:
            return "", False, RuntimeError(f"read base file: {exc}")
        if len(out) > WORKSPACE_FILE_LIMIT:
            return out[:WORKSPACE_FILE_LIMIT].decode("utf-8", errors="replace"), True, None
        if b"\x00" in out:
            return "", False, ValueError("binary files cannot be previewed")
        return out.decode("utf-8", errors="replace"), False, None
    return "", False, None


async def collect_workspace_log(ctx: Any, root: str, run: Any, name: str) -> tuple[dict[str, Any], Exception | None]:
    path, label, found = find_workspace_repository(root, run, name)
    if not found:
        return {}, ValueError("repository not found")
    if not os.path.exists(os.path.join(path, ".git")):
        return sorted_map({"repository": label, "branch": "", "head": "", "commits": []}), None
    branch = ""
    head = ""
    with contextlib.suppress(Exception):
        branch = (await asyncio.wait_for(_read_git(ctx, path, "rev-parse", "--abbrev-ref", "HEAD"), timeout=5.0)).decode(
            "utf-8", errors="replace"
        ).strip()
    with contextlib.suppress(Exception):
        head = (await asyncio.wait_for(_read_git(ctx, path, "rev-parse", "HEAD"), timeout=5.0)).decode(
            "utf-8", errors="replace"
        ).strip()
    try:
        out = await asyncio.wait_for(
            _read_git(ctx, path, "log", "-n", str(WORKSPACE_LOG_LIMIT), "--format=%H%x1f%P%x1f%s%x1f%an%x1f%at"),
            timeout=5.0,
        )
    except Exception:
        return sorted_map({"repository": label, "branch": branch, "head": head, "commits": []}), None
    commits: list[dict[str, Any]] = []
    for line in out.decode("utf-8", errors="replace").split("\n"):
        if line.strip() == "":
            continue
        parts = line.split("\x1f")
        if len(parts) < 5:
            continue
        parents = [p for p in parts[1].split() if p]
        try:
            unix = int(parts[4].strip() or "0")
        except ValueError:
            unix = 0
        commits.append(
            {
                "id": parts[0].strip(),
                "parentIds": parents,
                "message": parts[2],
                "author": parts[3],
                "timestamp": unix * 1000,
            }
        )
    return sorted_map({"repository": label, "branch": branch, "head": head, "commits": commits}), None


async def collect_workspace_commit_files(
    ctx: Any, root: str, run: Any, name: str, commit_id: str
) -> tuple[list[dict[str, Any]], Exception | None]:
    commit, ok = safe_git_object_id(commit_id)
    if not ok:
        return [], ValueError("invalid commit id")
    path, label, found = find_workspace_repository(root, run, name)
    if not found:
        return [], ValueError("repository not found")
    if not os.path.exists(os.path.join(path, ".git")):
        return [], None
    try:
        out = await asyncio.wait_for(
            _read_git(
                ctx,
                path,
                "diff-tree",
                "--no-commit-id",
                "--name-status",
                "-r",
                "--root",
                "--no-renames",
                "-z",
                commit,
            ),
            timeout=5.0,
        )
    except Exception as exc:
        return [], RuntimeError(f"read commit files: {exc}")
    items = out.split(b"\x00")
    files: list[dict[str, Any]] = []
    i = 0
    while i + 1 < len(items):
        status_text = items[i].decode("utf-8", errors="replace").strip()
        rel = items[i + 1].decode("utf-8", errors="replace").strip()
        i += 2
        if status_text == "" or rel == "":
            continue
        full = os.path.join(label, rel).replace("\\", "/")
        if workspace_path_sensitive(full):
            continue
        files.append({"path": full, "status": status_text[0]})
    return files, None


async def read_workspace_git_blob(
    ctx: Any, root: str, run: Any, raw: str, ref: str
) -> tuple[str, int, Exception | None]:
    obj, ok = safe_git_object_id(ref)
    if not ok:
        return "", 0, ValueError("invalid git ref")
    rel, error = workspace_logical_path(raw)
    if error is not None:
        return "", 0, error
    for path, label in workspace_repository_roots(root, run):
        file_rel = rel
        if label != "":
            prefix = label.rstrip("/") + "/"
            if not rel.startswith(prefix) and rel != label:
                continue
            file_rel = rel[len(prefix):]
        if not os.path.exists(os.path.join(path, ".git")):
            continue
        try:
            out = await asyncio.wait_for(_read_git(ctx, path, "show", f"{obj}:{file_rel}"), timeout=5.0)
        except Exception:
            return "", 0, None
        if len(out) > WORKSPACE_FILE_LIMIT:
            return out[:WORKSPACE_FILE_LIMIT].decode("utf-8", errors="replace"), WORKSPACE_FILE_LIMIT, None
        if b"\x00" in out:
            return "", 0, ValueError("binary files cannot be previewed")
        return out.decode("utf-8", errors="replace"), len(out), None
    return "", 0, None


def _workspace_ctx_cancelled(ctx: Any) -> bool:
    if ctx is None:
        return False
    for name in ("is_set", "is_cancelled", "cancelled"):
        fn = getattr(ctx, name, None)
        if not callable(fn):
            continue
        try:
            if fn():
                return True
        except Exception:
            continue
    fn = getattr(ctx, "error", None)
    if callable(fn):
        try:
            if fn() is not None:
                return True
        except Exception:
            pass
    return False


def search_workspace(ctx: Any, root: str, query: str) -> tuple[list[dict[str, Any]], bool, Exception | None]:
    entries, tree_truncated, error = read_workspace_tree(root, "")
    if error is not None:
        return [], False, error
    needle = (query or "").lower()
    results: list[dict[str, Any]] = []
    scanned = 0
    truncated = tree_truncated
    for entry in entries:
        if _workspace_ctx_cancelled(ctx):
            return [], False, RuntimeError("context canceled")
        if entry.get("type") != "file" or int(entry.get("size") or 0) > WORKSPACE_SEARCH_FILE_LIMIT:
            continue
        if scanned + int(entry.get("size") or 0) > WORKSPACE_SEARCH_TOTAL_LIMIT:
            truncated = True
            break
        scanned += int(entry.get("size") or 0)
        content, _size, read_error = read_workspace_file(root, str(entry.get("path") or ""))
        if read_error is not None:
            continue
        for line_index, line in enumerate(content.split("\n")):
            if needle not in line.lower():
                continue
            preview = line.strip()
            if len(preview) > 240:
                preview = preview[:240] + "…"
            results.append({"path": entry["path"], "line": line_index + 1, "preview": preview})
            if len(results) >= WORKSPACE_UNBOUND_SEARCH_LIMIT:
                return results, True, None
    return results, truncated, None


def workspace_browse_operation(route: str, base: str = "") -> str:
    mapping = {
        "/api/runs/:id/workspace": _workspace_op("Info", "info"),
        "/api/runs/:id/workspace/tree": _workspace_op("Tree", "tree"),
        "/api/runs/:id/workspace/file": _workspace_op("File", "file"),
        "/api/runs/:id/workspace/log": _workspace_op("Log", "log"),
        "/api/runs/:id/workspace/commit": _workspace_op("Commit", "commit"),
        "/api/runs/:id/workspace/search": _workspace_op("Search", "search"),
    }
    if route in mapping:
        return mapping[route]
    if route == "/api/runs/:id/workspace/diff":
        if base == "recorded":
            return _workspace_op("ReviewDiff", "review_diff")
        return _workspace_op("Diff", "diff")
    return ""


def respond_workspace_error(request: Request | None, error: Exception) -> Any:
    status = 404 if isinstance(error, FileNotFoundError) else 400
    return gh.json_response({"error": str(error)}, status)


def workspace_error_status(status: int) -> int:
    if status < 400 or status > 599:
        return 400
    return status


def _maybe_json(payload: Any) -> Any:
    if isinstance(payload, (bytes, bytearray)):
        payload = bytes(payload).decode("utf-8", errors="replace")
    if isinstance(payload, str):
        try:
            return json.loads(payload)
        except Exception:
            return None
    return payload


def _payload_bytes(payload: Any) -> bytes:
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload)
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return gh.go_json_marshal(payload if payload is not None else {}).encode("utf-8")


def _req_is_file_operation(operation: str) -> bool:
    return operation in (
        _workspace_op("Tree", "tree"),
        _workspace_op("File", "file"),
        _workspace_op("Write", "write"),
        _workspace_op("Search", "search"),
    )


def _req_reads_git(operation: str, ref: str = "") -> bool:
    if operation in (
        _workspace_op("Info", "info"),
        _workspace_op("ReviewDiff", "review_diff"),
        _workspace_op("Diff", "diff"),
        _workspace_op("Log", "log"),
        _workspace_op("Commit", "commit"),
    ):
        return True
    if operation == _workspace_op("File", "file"):
        return ref != ""
    return False


def _runner_request(run: Any, operation: str, **extra: Any) -> Any:
    try:
        from hhcortex.domain import models

        ctx = getattr(run, "execution_context", None)
        return models.RunnerWorkspaceRequest(
            run_id=runner_workspace_run_id(run),
            run_status=getattr(run, "status", ""),
            workspace_layout=getattr(ctx, "runner_workspace_layout", ""),
            operation=operation,
            repositories=_repo_contexts(run),
            **extra,
        )
    except Exception:

        class _Req:
            def __init__(self, **values: Any) -> None:
                for key, value in values.items():
                    setattr(self, key, value)

        ctx = getattr(run, "execution_context", None)
        values = {
            "run_id": runner_workspace_run_id(run),
            "run_status": getattr(run, "status", ""),
            "workspace_layout": getattr(ctx, "runner_workspace_layout", ""),
            "operation": operation,
            "repositories": _repo_contexts(run),
        }
        values.update(extra)
        return _Req(**values)


class RunWorkspaceMixin(RunAccessMixin):
    async def workspace_owner(self, run: Any) -> tuple[Any, bool]:
        ident = workspace_run_ident(run)
        runner_id = await call_engine(
            self, "run_execution_runner", "RunExecutionRunner", args=(run,), default=""
        ) or ""
        if ident == getattr(run, "id", "") or (
            runner_workspace_run_id(run) == getattr(run, "id", "") and runner_id != ""
        ):
            return run, True
        runs = subrepo(self, "runs")
        owner = await gh.await_maybe(runs.run_header(ident)) if runs is not None else None
        if (
            owner is None
            or getattr(owner, "id", "") == ""
            or getattr(getattr(owner, "execution_context", None), "project_id", "")
            != getattr(getattr(run, "execution_context", None), "project_id", "")
            or workspace_run_ident(owner) != getattr(owner, "id", "")
        ):
            return type(run)(), False
        owner_ctx = getattr(owner, "execution_context", None)
        run_ctx = getattr(run, "execution_context", None)
        if getattr(owner_ctx, "project_id", "") != getattr(run_ctx, "project_id", ""):
            return type(run)(), False
        try:
            from hhcortex.domain.run import run_is_personal_workspace

            if run_is_personal_workspace(owner):
                return type(run)(), False
        except Exception:
            pass
        return owner, True

    async def native_workspace_location(self, request: Request, run: Any, runner_id: str) -> dict[str, Any] | None:
        uses_native = await call_engine(
            self, "run_uses_native_sandbox", "RunUsesNativeSandbox", args=(run,), default=False
        )
        if not uses_native:
            return None
        if runner_id == "":
            is_admin = False
            try:
                is_admin = await ac.is_platform_admin(request, self.server)
            except Exception:
                pass
            show = bool(is_admin)
            loc: dict[str, Any] = {"machineName": _platform_runner_name(), "kind": "platform", "_show": show}
            return loc
        runners = subrepo(self, "runners")
        runner = await gh.await_maybe(runners.runner(runner_id)) if runners is not None else None
        if runner is None or not getattr(runner, "id", ""):
            return {"machineName": runner_id, "kind": "runner", "_show": False}
        name = str(getattr(runner, "name", "") or "").strip() or str(getattr(runner, "id", "") or "")
        user = await ac.request_user(request, True, self.server)
        signed_in = user is not None
        owner_user_id = int(getattr(runner, "owner_user_id", 0) or 0)
        if owner_user_id == 0:
            try:
                show = bool(await ac.is_platform_admin(request, self.server))
            except Exception:
                show = False
        else:
            show = signed_in and int(getattr(user, "id", 0) or 0) == owner_user_id
        return {"machineName": name, "kind": "runner", "_show": bool(show)}

    def _location_wire(self, location: dict[str, Any], host_path: str = "") -> dict[str, Any]:
        out: dict[str, Any] = {"machineName": location.get("machineName", ""), "kind": location.get("kind", "")}
        if location.get("_show") and host_path:
            out["hostPath"] = host_path
        return out

    async def _lifecycle_info(self, request: Request, run: Any, payload: dict[str, Any], allow_restore: bool) -> None:
        fn = getattr(self, "workspace_lifecycle_info", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                await gh.await_maybe(fn(request, run, payload, allow_restore))

    async def _touch_workspace_browse(self, request: Request, run: Any) -> None:
        fn = getattr(self, "touch_workspace_browse", None)
        if callable(fn):
            with contextlib.suppress(Exception):
                await gh.await_maybe(fn(request, run))

    async def respond_workspace_unavailable(
        self, request: Request, run: Any, owner: Any, status: int, reason: str, allow_restore: bool
    ) -> Any:
        if route_template(self.server, request) != "/api/runs/:id/workspace":
            return gh.json_response({"error": reason}, status)
        payload = workspace_unavailable_payload(run, reason)
        payload["unavailableStatus"] = status
        if getattr(owner, "id", ""):
            runner_id = await call_engine(
                self, "run_execution_runner", "RunExecutionRunner", args=(owner,), default=""
            ) or ""
            if runner_id != "" or getattr(owner, "workspace_host", ""):
                location = await self.native_workspace_location(request, run, runner_id)
                if location is not None:
                    payload["location"] = self._location_wire(location)
            await self._lifecycle_info(request, owner, payload, allow_restore)
        return gh.json_response(payload)

    async def respond_workspace_git_unavailable(self, request: Request, operation: str, run: Any) -> Any:
        payload: dict[str, Any] = {
            "gitUnavailable": True,
            "warning": WORKSPACE_GIT_UNAVAILABLE_WARNING,
        }
        if operation == _workspace_op("Log", "log"):
            payload.update(
                {
                    "repository": gh.query(request, "repository"),
                    "branch": "",
                    "head": "",
                    "commits": [],
                }
            )
        elif operation == _workspace_op("Commit", "commit"):
            payload.update({"id": gh.query(request, "id"), "files": []})
        elif operation == _workspace_op("Diff", "diff"):
            payload.update({"diff": "", "truncated": False})
        elif operation == _workspace_op("ReviewDiff", "review_diff"):
            sections = []
            for repo in _repo_contexts(run):
                sections.append(
                    {"repository": getattr(repo, "workspace_dir", ""), "problem": "diff_unavailable"}
                )
            return gh.json_response(sections)
        else:
            payload["error"] = WORKSPACE_GIT_UNAVAILABLE_WARNING
            return gh.json_response(payload, 503)
        return gh.json_response(sorted_map(payload))

    async def request_runner_workspace(
        self, request: Request, runner_id: str, req_obj: Any
    ) -> tuple[Any, int, str]:
        runners = subrepo(self, "runners")
        runner = await gh.await_maybe(runners.runner(runner_id)) if runners is not None else None
        if runner is None or not getattr(runner, "id", ""):
            return None, 410, "执行机器 Daemon 已卸载，工作区已随之删除；重新连接执行机器也无法恢复此工作区"
        controls = getattr(self, "runner_controls", None)
        if controls is None:
            return None, 503, "远程工作区通道未配置"
        try:
            response = await asyncio.wait_for(
                gh.await_maybe(controls.request_workspace(runner_id, req_obj)), timeout=12.0
            )
        except TimeoutError:
            return None, 409, "远程工作区读取超时"
        except Exception as exc:
            text = str(exc)
            if "unavailable" in text.lower():
                reason = "远程执行机器当前离线或工作区通道不可用"
            else:
                reason = "远程工作区读取超时" if "timeout" in text.lower() else "远程执行机器当前离线或工作区通道不可用"
            return None, 409, reason
        return response, 0, ""

    async def probe_runner_workspace(self, request: Request, owner: Any, runner_id: str) -> tuple[int, str]:
        req_obj = _runner_request(owner, _workspace_op("Info", "info"))
        response, status, reason = await self.request_runner_workspace(request, runner_id, req_obj)
        if status != 0:
            return status, reason
        cleaned = getattr(owner, "workspace_cleaned_at", None) is not None
        if getattr(response, "status", 0) == 404 and cleaned:
            return 0, ""
        err_text = getattr(response, "error", "") or ""
        if err_text != "":
            return workspace_error_status(int(getattr(response, "status", 0) or 0)), err_text
        payload = getattr(response, "payload", None)
        if payload is None or (isinstance(payload, (bytes, bytearray, str)) and len(payload) == 0):
            return 502, "远程执行机器返回了空响应"
        return 0, ""

    async def proxy_runner_workspace(self, request: Request, run: Any, owner: Any, runner_id: str) -> Any:
        template = route_template(self.server, request)
        operation = workspace_browse_operation(template, gh.query(request, "base"))
        if operation == "":
            return gh.json_response({"error": "not found"}, 404)
        path = gh.query(request, "path")
        repository = gh.query(request, "repository").strip()
        if repository != "" and operation in (
            _workspace_op("Log", "log"),
            _workspace_op("Commit", "commit"),
        ):
            path = repository
        ref = gh.query(request, "ref").strip() or gh.query(request, "id").strip()
        req_obj = _runner_request(run, operation, path=path, query=gh.query(request, "q"), ref=ref)
        if (
            run_is_workspace(run)
            and len(req_obj.repositories) == 0
            and getattr(req_obj, "workspace_layout", "") == _shared_layout()
            and _req_reads_git(operation, ref)
        ):
            engine = getattr(self, "engine", None)
            bind = getattr(engine, "bind_conversation_git_read", None) or getattr(
                engine, "BindConversationGitRead", None
            )
            if callable(bind):
                try:
                    await gh.await_maybe(bind(run, req_obj))
                except Exception as exc:
                    return respond_workspace_error(request, exc)
        location = None
        if operation == _workspace_op("Info", "info"):
            location = await self.native_workspace_location(request, run, runner_id)
            req_obj.include_host_path = bool(location is not None and location.get("_show"))
        response, status, reason = await self.request_runner_workspace(request, runner_id, req_obj)
        if status == 503:
            return gh.json_response({"error": reason}, 503)
        if status != 0:
            return await self.respond_workspace_unavailable(request, run, owner, status, reason, False)
        err_text = getattr(response, "error", "") or ""
        if err_text != "":
            err_status = workspace_error_status(int(getattr(response, "status", 0) or 0))
            if operation == _workspace_op("Info", "info") and err_status == 404:
                return await self.respond_workspace_unavailable(request, run, owner, err_status, err_text, False)
            return gh.json_response({"error": err_text}, err_status)
        payload_raw = getattr(response, "payload", None)
        if payload_raw is None or (isinstance(payload_raw, (bytes, bytearray, str)) and len(payload_raw) == 0):
            return gh.json_response({"error": "远程执行机器返回了空响应"}, 502)
        if operation != _workspace_op("Info", "info"):
            await self._touch_workspace_browse(request, owner)
        if operation == _workspace_op("Info", "info"):
            parsed = _maybe_json(payload_raw)
            if isinstance(parsed, dict):
                parsed["readOnly"] = not await self.workspace_writable(request, run)
                parsed["pauseRequested"] = bool(getattr(run, "pause_requested", False))
                parsed["repositoryDetails"] = workspace_repository_details(run)
                parsed.pop("location", None)
                if location is not None:
                    host_path = ""
                    if parsed.get("available") is True and location.get("_show"):
                        candidate = str(getattr(response, "host_path", "") or "")
                        if candidate and os.path.isabs(candidate):
                            host_path = candidate
                    parsed["location"] = self._location_wire(location, host_path)
                await self._lifecycle_info(request, owner, parsed, True)
                return gh.json_response(parsed)
        return Response(content=_payload_bytes(payload_raw), status_code=200, media_type="application/json; charset=utf-8")

    async def run_workspace(self, request: Request) -> Any:
        runs = subrepo(self, "runs")
        run = await gh.await_maybe(runs.run_state(path_param(request, "id"))) if runs is not None else None
        if run is None:
            return gh.json_response({"error": "run not found"}, 404)
        owner, ok = await self.workspace_owner(run)
        if not ok:
            return await self.respond_workspace_unavailable(
                request, run, type(run)(), 410, "共享工作区所属运行已不可用", False
            )
        runner_id = await call_engine(
            self, "run_execution_runner", "RunExecutionRunner", args=(owner,), default=""
        ) or ""
        template = route_template(self.server, request)
        if getattr(owner, "workspace_cleaned_at", None) is not None:
            if runner_id != "" and template == "/api/runs/:id/workspace":
                status, reason = await self.probe_runner_workspace(request, owner, runner_id)
                if status != 0:
                    return await self.respond_workspace_unavailable(request, run, owner, status, reason, False)
            return await self.respond_workspace_unavailable(
                request,
                run,
                owner,
                410,
                "工作区已回收。有保存的快照时可按需恢复，达到空闲时限后会再次回收",
                True,
            )
        if runner_id != "":
            return await self.proxy_runner_workspace(request, run, owner, runner_id)

        workspace = owner
        if str(getattr(workspace, "workspace_root", "") or "").strip() == "":
            try:
                workspace.workspace_host = run.workspace_host
                workspace.workspace_root = run.workspace_root
            except Exception:

                class _WS:
                    pass

                workspace = _WS()
                workspace.id = owner.id
                workspace.status = owner.status
                workspace.workspace_root = run.workspace_root
                workspace.workspace_host = run.workspace_host
                workspace.execution_context = owner.execution_context
        local = getattr(self, "engine", None)
        local_fn = getattr(local, "local_run_workspace", None) or getattr(local, "LocalRunWorkspace", None)
        root, reason = "", ""
        if callable(local_fn):
            value = await gh.await_maybe(local_fn(workspace))
            if isinstance(value, tuple) and len(value) == 2:
                root, reason = str(value[0] or ""), str(value[1] or "")
            else:
                root = str(value or "")
        if reason == "" and not os.path.isdir(root):
            reason = "工作区尚未创建或已被清理"
        if reason != "":
            return await self.respond_workspace_unavailable(request, run, owner, 409, reason, True)

        base = gh.query(request, "base")
        operation = workspace_browse_operation(template, base)
        read_ref = gh.query(request, "ref")
        if _req_is_file_operation(operation):
            release = await self.acquire_workspace_file_slot(request, getattr(owner, "id", ""))
            if release is None:
                return gh.json_response({"error": "context deadline exceeded"}, 408)
            try:
                return await self._run_workspace_dispatch(
                    request, run, owner, root, template, operation, read_ref
                )
            finally:
                with contextlib.suppress(Exception):
                    release()
        return await self._run_workspace_dispatch(request, run, owner, root, template, operation, read_ref)

    async def _run_workspace_dispatch(
        self,
        request: Request,
        run: Any,
        owner: Any,
        root: str,
        template: str,
        operation: str,
        read_ref: str,
    ) -> Any:
        isolated_git = False
        git_unavailable = False
        browse_ctx = None
        if run_is_workspace(run) and len(_repo_contexts(run)) == 0 and _req_reads_git(operation, read_ref):
            try:
                from hhcortex.gitwork.checkouts import unbound_workspace_repositories

                discovered = unbound_workspace_repositories(root)
            except Exception:
                discovered = None
            if discovered:
                try:
                    run.repositories = discovered
                except Exception:
                    pass
                isolated_git = True
                engine = getattr(self, "engine", None)
                ctx_fn = getattr(engine, "conversation_git_read_context", None) or getattr(
                    engine, "ConversationGitReadContext", None
                )
                err: Exception | None = None
                if callable(ctx_fn):
                    try:
                        browse_ctx = await gh.await_maybe(ctx_fn(None, owner))
                    except Exception as exc:
                        err = exc
                if err is None and operation != _workspace_op("Info", "info"):
                    try:
                        await asyncio.wait_for(_read_git(browse_ctx, root, "--version"), timeout=5.0)
                    except Exception as exc:
                        err = exc
                git_unavailable = err is not None
                if git_unavailable and operation != _workspace_op("Info", "info"):
                    return await self.respond_workspace_git_unavailable(request, operation, run)

        if template != "/api/runs/:id/workspace":
            await self._touch_workspace_browse(request, owner)

        if template == "/api/runs/:id/workspace":
            changes: list[dict[str, Any]] = []
            warning = ""
            if not git_unavailable:
                changes, warning = await collect_workspace_changes(browse_ctx, root, run)
                git_unavailable = isolated_git and warning != ""
            payload: dict[str, Any] = {
                "available": True,
                "readOnly": not await self.workspace_writable(request, run),
                "runStatus": getattr(run, "status", ""),
                "pauseRequested": bool(getattr(run, "pause_requested", False)),
                "changes": changes,
                "repositories": collect_workspace_git_repositories(root, run),
                "warning": warning,
                "repositoryDetails": workspace_repository_details(run),
            }
            if git_unavailable:
                payload["gitUnavailable"] = True
                payload["warning"] = WORKSPACE_GIT_UNAVAILABLE_WARNING
            location = await self.native_workspace_location(request, run, "")
            if location is not None:
                host_path = os.path.abspath(root) if location.get("_show") else ""
                payload["location"] = self._location_wire(location, host_path)
            await self._lifecycle_info(request, owner, payload, True)
            return gh.json_response(payload)

        if template == "/api/runs/:id/workspace/tree":
            entries, truncated, error = read_workspace_tree(root, gh.query(request, "path"))
            if error is not None:
                return respond_workspace_error(request, error)
            return gh.json_response({"entries": entries, "truncated": truncated})

        if template == "/api/runs/:id/workspace/file":
            path = gh.query(request, "path").strip()
            if path == "":
                return gh.json_response({"error": "path is required"}, 400)
            ref = gh.query(request, "ref").strip()
            if ref != "":
                content, size, error = await read_workspace_git_blob(browse_ctx, root, run, path, ref)
                if error is not None:
                    return respond_workspace_error(request, error)
                return gh.json_response(
                    {"path": path.replace("\\", "/"), "content": content, "size": size, "ref": ref}
                )
            content, size, error = read_workspace_file(root, path)
            if error is not None:
                return respond_workspace_error(request, error)
            try:
                from hhcortex.runtime.workspace_edit import workspace_content_sha
            except Exception:
                import hashlib

                def workspace_content_sha(value: str) -> str:
                    return hashlib.sha256(value.encode("utf-8")).hexdigest()

            return gh.json_response(
                {
                    "path": path.replace("\\", "/"),
                    "content": content,
                    "size": size,
                    "sha256": workspace_content_sha(content),
                }
            )

        if template == "/api/runs/:id/workspace/log":
            payload, error = await collect_workspace_log(browse_ctx, root, run, gh.query(request, "repository"))
            if error is not None:
                return respond_workspace_error(request, error)
            return gh.json_response(payload)

        if template == "/api/runs/:id/workspace/commit":
            files, error = await collect_workspace_commit_files(
                browse_ctx, root, run, gh.query(request, "repository"), gh.query(request, "id")
            )
            if error is not None:
                return respond_workspace_error(request, error)
            return gh.json_response({"id": gh.query(request, "id").strip(), "files": files})

        if template == "/api/runs/:id/workspace/diff":
            if gh.query(request, "base") == "recorded":
                try:
                    from hhcortex.gitwork.review import workspace_review_diff

                    value = await gh.await_maybe(workspace_review_diff(browse_ctx, root, _repo_contexts(run)))
                    return gh.json_response(value)
                except Exception as exc:
                    return gh.respond(exc)
            path = gh.query(request, "path").strip()
            diff, truncated, error = await read_workspace_diff(browse_ctx, root, run, path)
            if error is not None:
                return respond_workspace_error(request, error)
            if path == "":
                return gh.json_response({"diff": diff, "truncated": truncated})
            original, original_truncated, error = await read_workspace_base_file(browse_ctx, root, run, path)
            if error is not None:
                return respond_workspace_error(request, error)
            modified, _size, error = read_workspace_file(root, path)
            if error is not None:
                return respond_workspace_error(request, error)
            return gh.json_response(
                {
                    "diff": diff,
                    "original": original,
                    "modified": modified,
                    "truncated": truncated or original_truncated,
                }
            )

        if template == "/api/runs/:id/workspace/search":
            query = gh.query(request, "q").strip()
            if len(query) < 2:
                return gh.json_response({"error": "q must contain at least 2 characters"}, 400)
            results, truncated, error = search_workspace(None, root, query)
            if error is not None:
                return respond_workspace_error(request, error)
            return gh.json_response({"results": results, "truncated": truncated})

        return gh.json_response({"error": "not found"}, 404)


def _shared_layout() -> str:
    return _op_const("RunnerWorkspaceLayoutShared", "shared")


def register_routes(server: Any) -> None:
    from .runs import runs_handler

    handler = runs_handler(server)
    server.get("/api/runs/:id/workspace", handler.run_workspace)
    server.get("/api/runs/:id/workspace/tree", handler.run_workspace)
    server.get("/api/runs/:id/workspace/file", handler.run_workspace)
    server.get("/api/runs/:id/workspace/log", handler.run_workspace)
    server.get("/api/runs/:id/workspace/commit", handler.run_workspace)
    server.get("/api/runs/:id/workspace/diff", handler.run_workspace)
    server.get("/api/runs/:id/workspace/search", handler.run_workspace)


__all__ = [
    "WORKSPACE_FILE_LIMIT",
    "WORKSPACE_GIT_UNAVAILABLE_WARNING",
    "WORKSPACE_LOG_LIMIT",
    "WORKSPACE_TREE_LIMIT",
    "RunWorkspaceMixin",
    "clone_url_without_credentials",
    "collect_workspace_changes",
    "collect_workspace_commit_files",
    "collect_workspace_git_repositories",
    "collect_workspace_log",
    "find_workspace_repository",
    "prune_empty_workspace_dirs",
    "read_workspace_base_file",
    "read_workspace_diff",
    "read_workspace_file",
    "read_workspace_git_blob",
    "read_workspace_tree",
    "register_routes",
    "resolve_workspace_path",
    "respond_workspace_error",
    "safe_git_object_id",
    "search_workspace",
    "workspace_browse_operation",
    "workspace_git_repository_name",
    "workspace_git_repository_query",
    "workspace_logical_path",
    "workspace_path_sensitive",
    "workspace_repository_details",
    "workspace_repository_roots",
    "workspace_tree_skipped",
    "workspace_unavailable_payload",
]