"""Persistent workspace root selection and per-run bindings."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unicodedata
from pathlib import Path

from hhcortex.domain.models import RunnerWorkspaceResponse, RunnerWorkspaceRootSettings


class _SavedWorkspaceRoots:
    def __init__(self, legacy: str, current: str) -> None:
        self.legacy = legacy
        self.current = current


def _go_abs(path: str) -> str:
    return os.path.abspath(path)


def _clean_path(path: str) -> str:
    return os.path.normpath(path)


def write_runner_state_file(path: str, raw: bytes) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def valid_workspace_owner(owner: str) -> bool:
    return bool(owner) and owner not in (".", "..") and safe_workspace_component(owner) == owner


def safe_workspace_component(value: str) -> str:
    out: list[str] = []
    for ch in value.strip():
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "-_.":
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)


class WorkspaceRoots:
    def __init__(self, directory: str, legacy: str, current: str) -> None:
        self.mu = threading.RLock()
        self.dir = directory
        self.legacy = legacy
        self.current = current
        self.bindings: dict[str, str] = {}


def load_workspace_roots(startup_root: str, state_path: str) -> WorkspaceRoots:
    initial = _go_abs(startup_root)
    directory = _go_abs(state_path + ".workspaces")
    roots = WorkspaceRoots(directory, initial, initial)
    roots_path = os.path.join(directory, "roots.json")
    try:
        raw = Path(roots_path).read_bytes()
    except FileNotFoundError:
        raw = None
    except OSError:
        raise
    if raw is not None:
        try:
            saved = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError(str(exc)) from exc
        if not isinstance(saved, dict):
            saved = {}
        legacy = saved.get("legacy", "")
        current = saved.get("current", "")
        if not isinstance(legacy, str) or not isinstance(current, str):
            raise ValueError("invalid saved workspace roots")
        if not os.path.isabs(legacy) or not os.path.isabs(current):
            raise ValueError("invalid saved workspace roots")
        roots.legacy, roots.current = legacy, current

    bindings_dir = os.path.join(directory, "bindings")
    try:
        names = sorted(os.listdir(bindings_dir))
    except FileNotFoundError:
        return roots
    for name in names:
        if not name.endswith(".root"):
            continue
        owner = name[:-5]
        try:
            binding = Path(bindings_dir, name).read_text(encoding="utf-8")
        except OSError:
            raise
        if not valid_workspace_owner(owner) or (binding != "" and not os.path.isabs(binding)):
            raise ValueError(f'invalid workspace binding "{name}"')
        roots.bindings[owner] = binding
    return roots


def relative_workspace_owner(workspace: str) -> str:
    trimmed = (workspace or "").strip().replace("/", os.sep)
    try:
        relative = os.path.normpath(trimmed)
    except Exception:
        return ""
    slash = relative.replace("\\", "/")
    parts = slash.split("/")
    runs = parts[0] if parts else ""
    owner = parts[1] if len(parts) > 1 else ""
    if runs == "runs" and valid_workspace_owner(owner):
        return owner
    return ""


def workspace_path_within(root: str, path: str) -> bool:
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        return False
    if os.path.isabs(relative):
        return False
    # Path locality check that rejects "." as well as "..".
    return relative not in (".", "..") and not relative.startswith(".." + os.sep)


def canonical_workspace_root(path: str) -> str:
    try:
        return os.path.realpath(path, strict=True)
    except FileNotFoundError:
        parent = os.path.dirname(path)
        if parent == path:
            raise
        resolved = canonical_workspace_root(parent)
        return os.path.join(resolved, os.path.basename(path))


def check_workspace_root_writable(path: str) -> None:
    runs = os.path.join(path, "runs")
    os.makedirs(runs, mode=0o700, exist_ok=True)
    if not os.path.isdir(runs) or os.path.islink(runs):
        raise ValueError(f'"{runs}" 必须是目录')
    fd, probe = tempfile.mkstemp(prefix=".workspace-write-", dir=runs)
    try:
        os.close(fd)
    finally:
        try:
            os.unlink(probe)
        except OSError:
            pass


def _has_control(value: str) -> bool:
    return any(unicodedata.category(ch) == "Cc" for ch in value)


def set_default(roots: WorkspaceRoots, ctx, path: str) -> str:
    if not os.path.isabs(path) or _has_control(path):
        raise ValueError("请输入执行机器上的绝对路径。")
    try:
        resolved = canonical_workspace_root(os.path.normpath(path))
    except OSError as exc:
        raise ValueError(f"无法解析工作区根目录：{exc}") from exc
    with roots.mu:
        _check_ctx(ctx)
        if resolved == roots.current:
            return resolved
        validate_root_location(roots, resolved)
        try:
            check_workspace_root_writable(resolved)
        except OSError as exc:
            raise ValueError(f"执行机器无法写入工作区根目录：{exc}") from exc
        except ValueError as exc:
            raise ValueError(f"执行机器无法写入工作区根目录：{exc}") from exc
        _check_ctx(ctx)
        saved = json.dumps({"legacy": roots.legacy, "current": resolved}).encode("utf-8")
        try:
            write_runner_state_file(os.path.join(roots.dir, "roots.json"), saved)
        except OSError as exc:
            raise ValueError(f"无法保存工作区根目录：{exc}") from exc
        roots.current = resolved
        return resolved


def _check_ctx(ctx) -> None:
    if ctx is None:
        return
    try:
        if hasattr(ctx, "raise_if_cancelled"):
            ctx.raise_if_cancelled()
        elif hasattr(ctx, "cancelled") and ctx.cancelled():
            raise RuntimeError("context canceled")
    except RuntimeError:
        raise


def validate_root_location(roots: WorkspaceRoots, path: str) -> None:
    state_dir = canonical_workspace_root(roots.dir)
    namespaces = ("runs", ".conversations")
    for namespace in namespaces:
        if workspace_path_within(os.path.join(path, namespace), state_dir):
            raise ValueError("工作区根目录的子目录覆盖了 Runner 状态目录")
    known = {roots.legacy, roots.current}
    known.update(root for root in roots.bindings.values() if root)
    for root in known:
        other = canonical_workspace_root(root)
        for namespace in namespaces:
            existing = canonical_workspace_root(os.path.join(other, namespace))
            if workspace_path_within(os.path.join(path, namespace), other) or workspace_path_within(existing, path):
                raise ValueError("工作区根目录与现有工作区重叠")


def workspace_base(daemon, owner: str) -> str:
    roots = getattr(daemon, "workspace_roots", None)
    if roots is None or not owner:
        return daemon.cfg.default_workspace_root
    with roots.mu:
        base = roots.bindings.get(owner, "")
        if base:
            return base
        return roots.legacy


def bind_workspace(daemon, owner: str, allow_new_root: bool) -> None:
    roots = getattr(daemon, "workspace_roots", None)
    if roots is None or not owner:
        return
    with roots.mu:
        if owner in roots.bindings:
            return
        binding = ""
        if allow_new_root and roots.current != roots.legacy:
            legacy_run = os.path.join(roots.legacy, "runs", owner)
            try:
                os.lstat(legacy_run)
            except FileNotFoundError:
                binding = roots.current
            except OSError:
                raise
        path = os.path.join(roots.dir, "bindings", owner + ".root")
        write_runner_state_file(path, binding.encode("utf-8"))
        roots.bindings[owner] = binding


def workspace_root_settings(daemon, ctx, settings: RunnerWorkspaceRootSettings | None) -> RunnerWorkspaceResponse:
    from .workspace import runner_workspace_payload

    roots = getattr(daemon, "workspace_roots", None)
    if roots is None:
        return RunnerWorkspaceResponse(status=500, error="Runner 工作区配置不可用")
    if settings is None:
        with roots.mu:
            return runner_workspace_payload(RunnerWorkspaceRootSettings(path=roots.current))
    try:
        path = set_default(roots, ctx, settings.path)
    except Exception as exc:
        return RunnerWorkspaceResponse(status=400, error=str(exc))
    return runner_workspace_payload(RunnerWorkspaceRootSettings(path=path))


__all__ = [
    "WorkspaceRoots",
    "bind_workspace",
    "canonical_workspace_root",
    "check_workspace_root_writable",
    "load_workspace_roots",
    "relative_workspace_owner",
    "safe_workspace_component",
    "set_default",
    "valid_workspace_owner",
    "validate_root_location",
    "workspace_base",
    "workspace_path_within",
    "workspace_root_settings",
    "write_runner_state_file",
]