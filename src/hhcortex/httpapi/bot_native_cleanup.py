"""Native CLI log cleanup for Bot turns."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from typing import Any

BOT_NATIVE_SCOPE_HOME = "assistant-cli-home"
ASSISTANT_ENGINE_CODEBUDDY = "codebuddy"
ASSISTANT_ENGINE_CODEX = "codex"
ASSISTANT_ENGINE_CLAUDE = "claude-code"

BOT_NATIVE_CLEANUP_REMOVED = "removed"
BOT_NATIVE_CLEANUP_MISSING = "missing"
BOT_NATIVE_CLEANUP_ERROR = "error"
BOT_NATIVE_CLEANUP_UNSUPPORTED = "unsupported"

_codex_threads_lock = threading.Lock()


def bot_native_session_id_ok(session_id: str) -> bool:
    value = str(session_id or "").strip()
    if len(value) < 8 or len(value) > 191 or value in (".", ".."):
        return False
    return not any(ch in value for ch in "/\\*?[]\x00")


def _assistant_cli_session_name(name: str, session_id: str) -> bool:
    return name == session_id or name.startswith(session_id + ".")


def _assistant_cli_home(user_id: int) -> str:
    try:
        from .assistant_attachment_sweep import assistant_session_root

        return os.path.join(assistant_session_root(int(user_id)), "home")
    except Exception:
        base = os.environ.get("AGENTFLOW_ASSISTANT_SESSION_DIR", "").strip()
        if not base:
            base = os.path.expanduser("~")
            base = os.path.join(base, ".agentflow", "assistant")
        return os.path.join(base, str(int(user_id)), "home")


def _session_root(user_id: int) -> str:
    try:
        from .assistant_attachment_sweep import assistant_session_root

        return assistant_session_root(int(user_id))
    except Exception:
        return os.path.dirname(_assistant_cli_home(user_id))


def _codex_threads_path(root: str) -> str:
    try:
        from .assistant_engine_cli import codex_threads_path

        return codex_threads_path(root)
    except Exception:
        return os.path.join(root, "codex-threads.json")


def bot_native_engine_roots(
    engine: str, home: str
) -> tuple[list[str] | None, Callable[[str, dict[str, str]], tuple[str, bool]] | None]:
    def by_name(name: str, ids: dict[str, str]) -> tuple[str, bool]:
        for session_id, mapping in ids.items():
            if _assistant_cli_session_name(name, session_id):
                return mapping, True
        return "", False

    engine = str(engine or "")
    if engine in ("", ASSISTANT_ENGINE_CODEBUDDY):
        return [
            os.path.join(home, ".codebuddy", "projects"),
            os.path.join(home, ".codebuddy", "sessions"),
        ], by_name
    if engine == ASSISTANT_ENGINE_CLAUDE:
        return [os.path.join(home, ".claude", "projects")], by_name
    if engine == ASSISTANT_ENGINE_CODEX:
        def codex_matcher(name: str, ids: dict[str, str]) -> tuple[str, bool]:
            if not name.startswith("rollout-") or not name.endswith(".jsonl"):
                return "", False
            for session_id, mapping in ids.items():
                if name.endswith("-" + session_id + ".jsonl"):
                    return mapping, True
            return "", False

        return [os.path.join(home, ".codex", "sessions")], codex_matcher
    return None, None


def _ensure_result(due: list[Any]) -> tuple[dict[str, Any], list[str]]:
    from hhcortex.repo.bot_retention import BotNativeCleanupResult

    results: dict[str, Any] = {}
    order: list[str] = []
    for item in due:
        item_id = getattr(item, "id", "")
        results[item_id] = BotNativeCleanupResult(id=item_id, status=BOT_NATIVE_CLEANUP_MISSING)
        order.append(item_id)
    return results, order


def _walk_matching(
    root: str,
    match: Callable[[str, dict[str, str]], tuple[str, bool]],
    ids: dict[str, str],
    results: dict[str, Any],
    home: str,
    cancelled: Callable[[], bool],
) -> None:
    if cancelled():
        return

    def walk(current: str, *, is_root: bool) -> None:
        if cancelled():
            return
        try:
            entries = list(os.scandir(current))
        except FileNotFoundError:
            if is_root:
                return
            return
        except OSError:
            if is_root:
                return
            return
        try:
            entries.sort(key=lambda e: e.name)
        except Exception:
            pass
        for entry in entries:
            if cancelled():
                return
            try:
                if entry.is_symlink():
                    continue
            except OSError:
                continue
            mapping, ok = match(entry.name, ids)
            path = entry.path
            if not ok:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if is_dir:
                    walk(path, is_root=False)
                continue
            res = results.get(mapping)
            if res is None:
                continue
            try:
                rel = os.path.relpath(path, home)
            except ValueError:
                rel = ".."
            if rel == ".." or rel.startswith(".." + os.sep) or rel.startswith(".."):
                res.status = BOT_NATIVE_CLEANUP_ERROR
                res.detail = "日志路径不在该用户的 CLI HOME 内"
                continue
            try:
                import shutil

                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
            except OSError:
                try:
                    # Fallback to removing a tree that appeared as a directory.
                    if os.path.isdir(path) and not os.path.islink(path):
                        import shutil

                        shutil.rmtree(path)
                    else:
                        raise
                except OSError:
                    res.status = BOT_NATIVE_CLEANUP_ERROR
                    res.detail = "删除失败：" + rel
                    continue
            res.paths.append(rel.replace(os.sep, "/"))
            if res.status != BOT_NATIVE_CLEANUP_ERROR:
                res.status = BOT_NATIVE_CLEANUP_REMOVED
            try:
                if entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                pass

    try:
        is_dir_root = os.path.isdir(root) and not os.path.islink(root)
    except OSError:
        is_dir_root = False
    if not is_dir_root:
        return
    walk(root, is_root=True)


def clean_bot_native_logs(ctx: Any, due: list[Any]) -> list[Any]:
    """Clean native CLI logs for finished Bot turns (blocking)."""

    results, order = _ensure_result(due)
    groups: dict[tuple[int, str], dict[str, str]] = {}
    codex_keys: dict[int, list[str]] = {}
    for item in due:
        res = results[item.id]
        if getattr(item, "storage_scope", "") != BOT_NATIVE_SCOPE_HOME or int(getattr(item, "user_id", 0) or 0) <= 0:
            res.status = BOT_NATIVE_CLEANUP_UNSUPPORTED
            res.detail = "未知的存储范围：" + str(getattr(item, "storage_scope", ""))
            continue
        roots, _ = bot_native_engine_roots(str(getattr(item, "engine", "") or ""), "")
        if roots is None:
            res.status = BOT_NATIVE_CLEANUP_UNSUPPORTED
            res.detail = "该 CLI 的原生日志位置未登记，需人工核查：" + str(getattr(item, "engine", ""))
            continue
        ids = [str(getattr(item, "native_id", "") or "")]
        if str(getattr(item, "engine", "") or "") != ASSISTANT_ENGINE_CODEX:
            ids.append(str(getattr(item, "requested_session_id", "") or ""))
        elif bot_native_session_id_ok(str(getattr(item, "requested_session_id", "") or "")):
            codex_keys.setdefault(int(item.user_id), []).append(str(item.requested_session_id))
        key = (int(item.user_id), str(getattr(item, "engine", "") or ""))
        for session_id in ids:
            if not bot_native_session_id_ok(session_id):
                continue
            bucket = groups.setdefault(key, {})
            bucket[session_id] = item.id

    def _cancelled() -> bool:
        if ctx is None:
            return False
        err_fn = getattr(ctx, "error", None)
        if callable(err_fn):
            try:
                return bool(err_fn())
            except Exception:
                return False
        if hasattr(ctx, "cancelled"):
            try:
                return bool(ctx.cancelled())
            except Exception:
                return False
        if isinstance(ctx, dict):
            return bool(ctx.get("cancelled") or ctx.get("done"))
        return False

    for (user_id, engine), ids in groups.items():
        if _cancelled():
            break
        home = _assistant_cli_home(user_id)
        try:
            info = os.lstat(home)
        except FileNotFoundError:
            continue
        except OSError:
            for mapping in ids.values():
                res = results.get(mapping)
                if res is not None:
                    res.status = BOT_NATIVE_CLEANUP_ERROR
                    res.detail = "CLI HOME 不可用或不是目录"
            continue
        import stat as stat_mod

        if not stat_mod.S_ISDIR(info.st_mode):
            for mapping in ids.values():
                res = results.get(mapping)
                if res is not None:
                    res.status = BOT_NATIVE_CLEANUP_ERROR
                    res.detail = "CLI HOME 不可用或不是目录"
            continue
        try:
            real_home = os.path.realpath(home)
        except OSError:
            continue
        roots, match = bot_native_engine_roots(engine, home)
        if roots is None or match is None:
            continue
        for root in roots:
            try:
                real = os.path.realpath(root)
            except OSError:
                continue
            try:
                trimmed = root.removeprefix(home)
                expected = os.path.join(real_home, trimmed.lstrip("/\\"))
            except Exception:
                continue
            if real != expected and os.path.normcase(real) != os.path.normcase(expected):
                continue
            _walk_matching(root, match, ids, results, home, _cancelled)

    for user_id, keys in codex_keys.items():
        _forget_codex_threads(_session_root(user_id), keys)

    out: list[Any] = []
    for item_id in order:
        res = results[item_id]
        res.paths = sorted(res.paths)
        if res.status == BOT_NATIVE_CLEANUP_MISSING and res.detail == "":
            res.detail = "未找到映射指向的日志文件（可能已被删除）"
        out.append(res)
    return out


def _forget_codex_threads(root: str, keys: list[str]) -> None:
    with _codex_threads_lock:
        path = _codex_threads_path(root)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        changed = False
        for key in keys:
            if key in data:
                del data[key]
                changed = True
        if not changed:
            return
        try:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except OSError:
            pass


botNativeSessionIDOK = bot_native_session_id_ok
botNativeEngineRoots = bot_native_engine_roots
cleanBotNativeLogs = clean_bot_native_logs
forgetCodexThreads = _forget_codex_threads


def register_routes(server: Any) -> None:
    return


__all__ = [
    "BOT_NATIVE_CLEANUP_ERROR",
    "BOT_NATIVE_CLEANUP_MISSING",
    "BOT_NATIVE_CLEANUP_REMOVED",
    "BOT_NATIVE_CLEANUP_UNSUPPORTED",
    "BOT_NATIVE_SCOPE_HOME",
    "bot_native_engine_roots",
    "bot_native_session_id_ok",
    "clean_bot_native_logs",
    "register_routes",
]