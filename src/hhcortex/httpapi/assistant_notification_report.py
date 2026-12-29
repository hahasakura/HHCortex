"""Notification report generation for assistant handlers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

NATIVE_TERMINAL_MAX_RETRIES = 2


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return default
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _report_errors() -> tuple[Exception, Exception, Exception, Exception]:
    try:
        from hhcortex.notification import (
            REPORT_CLI,
            REPORT_CREDENTIALS,
            REPORT_FORMAT,
            REPORT_MODEL,
        )

        return REPORT_CREDENTIALS, REPORT_MODEL, REPORT_CLI, REPORT_FORMAT
    except Exception:
        return (
            RuntimeError("report credentials unavailable"),
            RuntimeError("report model unavailable"),
            RuntimeError("report CLI unavailable"),
            RuntimeError("report format invalid"),
        )


def _resolve_feature_model(user: Any, model: str) -> Any:
    try:
        from .feature_model import resolve_feature_model

        return resolve_feature_model(user, model)
    except Exception:
        try:
            from .assistant_models import resolve_feature_model as fallback

            return fallback(user, model)
        except Exception:
            class _Missing(Exception):
                pass

            raise _Missing("feature model resolution unavailable") from None


def _ensure_session_dirs(user_id: int) -> None:
    try:
        from .assistant_attachment_sweep import ensure_assistant_session_dirs

        ensure_assistant_session_dirs(user_id)
        return
    except Exception:
        pass
    try:
        from .assistant_attachment_sweep import assistant_session_root

        Path(assistant_session_root(user_id)).mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def _session_root(user_id: int) -> str:
    try:
        from .assistant_attachment_sweep import assistant_session_root

        return assistant_session_root(user_id)
    except Exception:
        import tempfile

        return str(Path(tempfile.gettempdir()) / f"hhcortex-assistant-{user_id}")


def _lang_text(lang: Any, zh: str, en: str) -> str:
    return en if str(lang) == "en" else zh


async def generate_sop_report(handler: Any, ctx: Any, run: Any, model: str, prompt: str) -> Any:
    execution = _get(run, "execution_context", "ExecutionContext", default=None)
    lang = str(_get(execution, "language", "Language", default="zh") or "zh")
    system = _lang_text(
        lang,
        "你是整体交付报告编写者。只能根据提供的资料总结结果。仅允许调用 submit_notification_report，必须通过该工具提交报告，不能用普通文本代替。",
        "You write the overall delivery report in English from the supplied facts. Submit it with submit_notification_report. Ordinary text does not count as submission.",
    )
    return await generate_report(handler, ctx, run, model, prompt, system)


generateSOPReport = generate_sop_report


async def generate_report(handler: Any, ctx: Any, run: Any, model: str, prompt: str, system: str) -> Any:
    from hhcortex.domain.models import AINotificationContent

    report_credentials, report_model, report_cli, report_format = _report_errors()
    execution = _get(run, "execution_context", "ExecutionContext", default=None)
    user_id = int(_get(execution, "responsible_user_id", "ResponsibleUserID", default=0) or 0)
    from .assistant_models import resolve_feature_model
    from .assistant_preferences import repo_call

    user = await repo_call(handler, ("user", "User"), user_id, default=None)
    if user is None:
        raise report_credentials
    try:
        resolved = await _maybe(resolve_feature_model(user, model))
    except Exception as exc:
        if "feature model" in str(exc).lower() or type(exc).__name__ == "_Missing":
            raise report_model from None
        raise report_credentials from None
    model = resolved
    _ensure_session_dirs(int(_get(user, "id", "ID", default=0) or 0))
    try:
        from .agent_tool_native import start_agent_tool_session

        project_id = str(_get(execution, "project_id", "ProjectID", default="") or "")
        outcome = start_agent_tool_session(
            ctx,
            user,
            project_id,
            "report",
            {},
            run_id=str(_get(run, "id", "ID", default="") or ""),
        )
        session, files = await _unpack_session(outcome)
    except Exception:
        raise report_cli from None
    try:
        try:
            from .agent_tool_session import session_set_run_id, session_set_terminal_only

            session_set_run_id(session, str(_get(run, "id", "ID", default="") or ""))
            session_set_terminal_only(session)
        except Exception:
            pass
        try:
            session.run_id = str(_get(run, "id", "ID", default="") or "")
            setter = getattr(session, "set_terminal_only", None)
            if callable(setter):
                setter()
        except Exception:
            pass
        generate = _get(handler, "generate", default=None)
        if generate is None:
            async def generate(call_ctx: Any, input_text: str, user_obj: Any) -> tuple[str, Exception | None]:
                from .assistant_engine_cli import run_assistant_cli

                request = {
                    "prompt": input_text,
                    "model": model,
                    "user_id": _get(user_obj, "id", "ID", default=0),
                    "report_only": True,
                    "native": True,
                    "mcp_config": _get(files, "mcp_config", "MCPConfig", default=""),
                    "settings": _get(files, "settings", "Settings", default=""),
                    "system_prompt": system,
                }
                try:
                    raw, _session, err = await _maybe(run_assistant_cli(call_ctx, request, user_obj, None))
                    return raw, err
                except Exception as exc:
                    return "", exc

        for attempt in range(NATIVE_TERMINAL_MAX_RETRIES + 1):
            input_text = prompt
            if attempt > 0:
                input_text = (
                    _lang_text(
                        _request_lang(ctx),
                        "上一轮没有有效提交报告。请修正参数并调用 submit_notification_report；普通文本不会被接收。\n",
                        "The previous report was not accepted. Correct the parameters and call submit_notification_report.\n",
                    )
                    + prompt
                )
            cli_err: Any = None
            try:
                result = await _maybe(generate(ctx, input_text, user))
                if isinstance(result, tuple) and len(result) >= 2:
                    cli_err = result[1]
            except Exception as exc:
                cli_err = exc
            final = None
            take = getattr(session, "take_final", None) or getattr(session, "takeFinal", None)
            if callable(take):
                final = take()
            report = _get(final, "report", "Report", default=None)
            if report is not None:
                from .assistant_mcp import redact_assistant_secrets

                content = AINotificationContent(
                    title=redact_assistant_secrets(str(_get(report, "title", "Title", default="") or ""), user),
                    summary=redact_assistant_secrets(str(_get(report, "summary", "Summary", default="") or ""), user),
                    body=redact_assistant_secrets(str(_get(report, "body", "Body", default="") or ""), user),
                    simulated=bool(_get(report, "simulated", "Simulated", default=False)),
                )
                return content
            if _is_done(ctx):
                raise _cancelled_error(ctx)
            if cli_err is not None:
                retry = _should_retry_terminal(ctx, cli_err)
                if not retry:
                    raise report_cli from None
        raise report_format
    finally:
        close = getattr(session, "close", "Close", None)
        if callable(close):
            close()
        cleanup = getattr(files, "cleanup", "Cleanup", None)
        if callable(cleanup):
            cleanup()


generateReport = generate_report


def _request_lang(ctx: Any) -> str:
    try:
        from hhcortex import locale

        if ctx is not None and callable(getattr(locale, "from_context", None)):
            return str(locale.from_context() or "zh")
    except Exception:
        pass
    return "zh"


def _is_done(ctx: Any) -> bool:
    done = getattr(ctx, "done", None)
    if callable(done):
        try:
            return bool(done())
        except Exception:
            return False
    return False


def _cancelled_error(ctx: Any) -> Exception:
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            value = err()
        except Exception:
            value = None
        if isinstance(value, Exception):
            return value
        if value:
            return RuntimeError(str(value))
    return RuntimeError("context canceled")


def _should_retry_terminal(ctx: Any, err: Any) -> bool:
    try:
        from .agent_tool_native import native_should_retry_terminal

        return bool(native_should_retry_terminal(ctx, err))
    except Exception:
        return False


async def _unpack_session(value: Any) -> tuple[Any, Any]:
    try:
        from . import gin_helpers as gh

        value = await gh.await_maybe(value)
    except Exception:
        pass
    if isinstance(value, tuple):
        if len(value) >= 3:
            return value[0], value[1]
        if len(value) == 2:
            return value[0], value[1]
    session = _get(value, "session", default=value)
    files = _get(value, "files", default=value)
    return session, files


async def _maybe(value: Any) -> Any:
    try:
        from . import gin_helpers as gh

        return await gh.await_maybe(value)
    except Exception:
        return value


class AssistantNotificationReportMixin:
    """Report generation helpers attached to AssistantHandlers."""

    generate_sop_report = generate_sop_report
    generate_report = generate_report


class AssistantNotificationReportMixinAliases(AssistantNotificationReportMixin):
    generateSOPReport = generate_sop_report
    generateReport = generate_report


def register_routes(server: Any) -> None:
    """Notification report module owns no HTTP routes."""


__all__ = [
    "NATIVE_TERMINAL_MAX_RETRIES",
    "AssistantNotificationReportMixin",
    "generate_report",
    "generate_sop_report",
    "register_routes",
]