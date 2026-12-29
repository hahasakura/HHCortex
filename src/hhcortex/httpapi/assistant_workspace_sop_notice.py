"""LOOP workspace write notices."""

from __future__ import annotations

from typing import Any


def _terminal_run_status(status: str) -> bool:
    try:
        from hhcortex.domain.run_eval import terminal_run_status

        return bool(terminal_run_status(status))
    except Exception:
        return (status or "").strip() in {
            "completed",
            "failed",
            "cancelled",
            "canceled",
            "skipped",
            "timed_out",
            "timeout",
            "rejected",
        }


def _lang_text(lang: Any, zh: str, en: str) -> str:
    if lang is None:
        return zh
    if isinstance(lang, str):
        return en if lang == "en" else zh
    method = getattr(lang, "text", None) or getattr(lang, "Text", None)
    if callable(method):
        try:
            return method(zh, en)
        except Exception:
            pass
    try:
        from hhcortex import locale as locale_module

        return locale_module.text(str(lang), zh, en)
    except Exception:
        return zh


def _node_values(run: Any) -> list[Any]:
    nodes = getattr(run, "nodes", None)
    if nodes is None:
        return []
    if isinstance(nodes, dict):
        return [v for v in nodes.values() if v is not None]
    try:
        return [v for v in nodes if v is not None]
    except TypeError:
        return []


def sop_stopped(run: Any) -> bool:
    status = str(getattr(run, "status", "") or "")
    if _terminal_run_status(status):
        return True
    if status != "waiting" or not bool(getattr(run, "pause_requested", False)) or bool(
        getattr(run, "cancel_requested", False)
    ):
        return False
    for node in _node_values(run):
        if str(getattr(node, "status", "") or "") == "running":
            return False
    return True


def borrowed_sop_notice(run: Any, lang: Any) -> str:
    run_id = getattr(run, "id", "")
    status = getattr(run, "status", "")
    if _terminal_run_status(status):
        return _lang_text(
            lang,
            "LOOP 运行 %s 已结束（%s）：可以直接改文件、跑命令，已回收的工作区会先恢复快照；改完自己 git push 并开 PR，平台在本轮结束时把它登记到该 LOOP 的需求。",
            "LOOP run %s ended (%s). You can edit files and run commands. A reclaimed workspace is restored from its snapshot. Push your changes and open a PR. The platform links it to the requirement at the end of the turn.",
        ) % (run_id, status)
    if sop_stopped(run):
        return _lang_text(
            lang,
            "LOOP 运行 %s 已暂停：可以直接改文件、跑命令。改完调用 runs_resume 让 LOOP 带着改动继续并由它交付，或 runs_cancel 取消后自己提交。",
            "LOOP run %s is paused. You can edit files and run commands. Call runs_resume to continue and let the LOOP deliver it, or call runs_cancel to take over and deliver it yourself.",
        ) % (run_id,)
    if bool(getattr(run, "cancel_requested", False)):
        return _lang_text(
            lang,
            "LOOP 运行 %s 正在取消，当前节点停下后就可以改文件，稍后再试。",
            "LOOP run %s is cancelling. Wait for the current node to stop before editing files.",
        ) % (run_id,)
    if bool(getattr(run, "pause_requested", False)):
        return _lang_text(
            lang,
            "LOOP 运行 %s 正在暂停，当前节点停下后就可以改文件，稍后再试。",
            "LOOP run %s is pausing. Wait for the current node to stop before editing files.",
        ) % (run_id,)
    return _lang_text(
        lang,
        "LOOP 运行 %s（%s）执行中，工作区只能读取。用户要改代码时先 runs_pause 暂停后改、改完 runs_resume；或 runs_cancel 取消后接管自己提交。",
        "LOOP run %s (%s) is active and the workspace is read-only. To edit, call runs_pause first and then runs_resume when done, or call runs_cancel and take over.",
    ) % (run_id, status)


class AssistantWorkspaceSopNoticeMixin:
    """LOOP workspace notice helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "AssistantWorkspaceSopNoticeMixin",
    "borrowed_sop_notice",
    "register_routes",
    "sop_stopped",
]