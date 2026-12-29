"""Assistant generation diagnostics, collector and route.

* ``GET /api/assistant/sessions/:id/generations/:generationId/diagnostics``
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import datetime as dt
import hashlib
import json
import re
import threading
import time
from typing import Any
from urllib.parse import quote

from . import assistant_diagnostic_evidence as ev
from . import gin_helpers as gh
from .language import localize_assistant_failure, request_language

ASSISTANT_DIAGNOSTICS_REWRITE_INTERVAL_SECONDS = 10.0
ASSISTANT_DIAGNOSTICS_ATTEMPT_LIMIT = 16

_DIAGNOSTICS: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "hhcortex_assistant_diagnostics", default=None
)


def with_assistant_diagnostics(ctx: Any, collector: Any) -> Any:
    """Attach a diagnostics collector to a request context."""
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["assistant_diagnostics"] = collector
        return out
    _DIAGNOSTICS.set(collector)
    if ctx is not None:
        try:
            ctx.assistant_diagnostics = collector
        except Exception:
            pass
    return ctx


def assistant_diagnostics_from(ctx: Any = None) -> Any:
    """Return the diagnostics collector attached to ``ctx`` or the current context."""
    if isinstance(ctx, AssistantDiagnosticsCollector):
        return ctx
    if isinstance(ctx, dict):
        value = ctx.get("assistant_diagnostics")
        if value is not None:
            return value
    elif ctx is not None:
        value = getattr(ctx, "assistant_diagnostics", None)
        if value is not None:
            return value
        for key in ("state", "scope"):
            nested = getattr(ctx, key, None)
            if isinstance(nested, dict) and nested.get("assistant_diagnostics") is not None:
                return nested["assistant_diagnostics"]
    return _DIAGNOSTICS.get()

SUBMIT_ASSISTANT_REPLY_TOOL = "submit_assistant_reply"
SUBMIT_CLARIFICATION_TOOL = "submit_clarification"
SUBMIT_NOTIFICATION_REPORT_TOOL = "submit_notification_report"

# Live generation registry shared with the direct-generation path.  Keys are
# generation IDs; values expose ``diagnostics()`` or ``report``.
assistant_live_generations: dict[str, Any] = {}

_QUOTA_WORDING = (
    "insufficient_quota",
    "quota exceeded",
    "credit balance",
    "insufficient balance",
    "insufficient credits",
    "insufficient account balance",
    "insufficient_balance",
    "billing",
    "额度不足",
    "余额不足",
)
_MODEL_MISSING_RE = re.compile(
    r"(?i)\bmodel\s+[`'\"]?[^\s`'\"]*[`'\"]?\s*(?:does not exist|not found|is not available)",
)
_MAX_TURNS_RE = re.compile(r"max turns \(.*\) exceeded", re.IGNORECASE)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


def _normalize_time(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            return value.astimezone(dt.UTC).replace(tzinfo=None)
        return value
    if isinstance(value, (int, float)):
        try:
            return dt.datetime.fromtimestamp(float(value), tz=dt.UTC).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _is_cancelled(err: Any) -> bool:
    if err is None:
        return False
    if isinstance(err, (asyncio.CancelledError, TimeoutError)):
        return isinstance(err, asyncio.CancelledError)
    if type(err).__name__ in ("CancelledError", "CanceledError"):
        return True
    text = str(err).lower()
    return "context canceled" in text or "context cancelled" in text


def _is_timeout(err: Any, ctx: Any = None) -> bool:
    if isinstance(err, TimeoutError):
        return True
    text = str(err).lower()
    if "deadline exceeded" in text or "timed out" in text:
        return True
    if ctx is not None:
        getter = getattr(ctx, "deadline_exceeded", None)
        if callable(getter):
            try:
                return bool(getter())
            except Exception:
                return False
    return False


def _err_text(err: Any) -> str:
    return "" if err is None else str(err)


def _s(value: Any) -> str:
    return value if isinstance(value, str) else ""


def assistant_failure_generic(code: str) -> bool:
    return code in ("GENERATION_FAILED", "CLI_EXIT_NONZERO", "MISSING_RESULT")


def assistantCLIMaxTurns(text: str) -> bool:
    value = (text or "").strip().lower()
    return _MAX_TURNS_RE.match(value) is not None and value.endswith(") exceeded")


def _lang_text(lang: str, zh: str, en: str) -> str:
    return en if lang == "en" else zh


def _credential_from_error(err: Any) -> Any:
    try:
        from .assistant_engine_cli import AssistantCredentialError

        if isinstance(err, AssistantCredentialError):
            return err
    except Exception:
        pass
    return None


def assistante_quota_exceeded(f: Any, lang: str) -> Any:
    f.code, f.phase = "QUOTA_EXCEEDED", "provider"
    f.message = _lang_text(lang, "模型服务额度不足，无法继续生成", "Model provider quota is exhausted; generation cannot continue.")
    f.suggestion = _lang_text(lang, "请检查模型服务的余额或额度。", "Check your model provider balance or quota.")
    return f


def _classify_text(f: Any, err: Any, text: str, lang: str) -> Any:
    credential = _credential_from_error(err)
    if credential is not None:
        f.code, f.phase = "AUTHENTICATION_FAILED", "provider"
        f.message = _lang_text(lang, credential.message(), credential.english())
        f.status_code = int(getattr(credential, "status", 0) or 0)
        f.suggestion = _lang_text(lang, "请检查所用 CLI 的 API Key 和 Base URL。", "Check the CLI's API key and Base URL.")
        if f.status_code == 403:
            f.code = "PERMISSION_DENIED"
            f.suggestion = _lang_text(
                lang,
                "请向模型服务管理员确认该账号的项目和模型授权。",
                "Confirm project and model permissions for this account with your model provider administrator.",
            )
        return f
    status = ev.assistant_http_status(text)
    code_buddy_credential = credential is not None and getattr(credential, "engine", "") == "codebuddy"
    message = (text or "").lower()

    def has(*parts: str) -> bool:
        return any(part in message for part in parts)

    if status == 402:
        f.code, f.phase = "QUOTA_EXCEEDED", "provider"
        f.message = _lang_text(lang, "模型服务要求付款（HTTP 402）", "Model provider requires payment (HTTP 402).")
        f.suggestion = _lang_text(lang, "请检查模型服务账户的余额和计费状态。", "Check your model provider account balance and billing status.")
        if has("insufficient balance", "insufficient_balance", "余额不足"):
            f.message = _lang_text(lang, "模型服务账户余额不足（HTTP 402）", "Model provider account balance is insufficient (HTTP 402).")
    elif has("本机登录态"):
        f.code, f.phase = "RUNNER_LOGIN_REQUIRED", "setup"
        f.message = _lang_text(
            lang,
            "执行机器上的 CLI 本机登录态不可用，请检查执行机器上的 CLI 登录",
            "The CLI sign-in on the runner is unavailable. Check the CLI sign-in on that runner.",
        )
        f.suggestion = _lang_text(
            lang,
            "请在运行 Runner 的系统账户下检查 CLI 登录，或切换到个人凭证。",
            "Check the CLI sign-in under the runner's system user, or switch to personal credentials.",
        )
    elif has("执行机器需升级至"):
        f.code, f.phase = "EXECUTION_MACHINE_UPDATE_REQUIRED", "setup"
        f.message = _lang_text(lang, "执行机器版本过低，请升级 Runner 后重试", "The runner version is too old. Upgrade the runner and retry.")
        f.suggestion = _lang_text(lang, "请升级执行机器上的 Runner 后重试。", "Upgrade the runner on the machine and retry.")
    elif has("执行机器未安装 cli"):
        f.code, f.phase = "EXECUTION_MACHINE_CLI_MISSING", "setup"
        f.message = _lang_text(lang, "执行机器未安装当前对话所选的 CLI", "The runner does not have the selected CLI installed.")
        f.suggestion = _lang_text(
            lang,
            "请在执行机器上安装该 CLI 并重启 Runner，或切换到这台机器已安装的执行器，或改用其他执行机器。",
            "Install the CLI on the runner and restart it, switch to an executor installed on that machine, or pick another runner.",
        )
    elif has(*_QUOTA_WORDING):
        f = assistante_quota_exceeded(f, lang)
    elif has("rate limit", "rate_limit", "too many requests", "http 429", "status 429", "status code 429", "status=429"):
        f.code, f.phase = "RATE_LIMITED", "provider"
        f.message = _lang_text(lang, "模型服务请求过于频繁（429）", "Model provider rate limit reached (HTTP 429).")
        f.suggestion = _lang_text(lang, "请稍后再试，或检查模型服务的限流配置。", "Try again later or check your model provider's rate limits.")
    elif status == 403:
        f.code, f.phase = "PERMISSION_DENIED", "provider"
        f.message = _lang_text(lang, "模型服务拒绝访问（HTTP 403）", "Model provider denied access (HTTP 403).")
        f.suggestion = _lang_text(lang, "请检查 API Key 的权限及模型访问范围。", "Check the API key's permissions and allowed models.")
    elif status == 401 or has(
        "unauthorized",
        "invalid api key",
        "invalid_api_key",
        "invalid token",
        "api key expired",
        "invalid credential",
        "authentication_error",
    ):
        f.code, f.phase = "AUTHENTICATION_FAILED", "provider"
        f.message = _lang_text(
            lang,
            "模型服务凭据无效或已过期，请检查个人配置后重试",
            "Model provider credentials are invalid or expired. Check your settings and retry.",
        )
        f.suggestion = _lang_text(lang, "请检查所用 CLI 的 API Key 和 Base URL。", "Check the CLI's API key and Base URL.")
    elif has("payment required"):
        f = assistante_quota_exceeded(f, lang)
    elif has("forbidden"):
        f.code, f.phase = "PERMISSION_DENIED", "provider"
        f.message = _lang_text(lang, "模型服务拒绝访问", "Model provider denied access.")
        f.suggestion = _lang_text(lang, "请检查 API Key 的权限及模型访问范围。", "Check the API key's permissions and allowed models.")
    elif has(
        "context_length",
        "context window",
        "context_window_exceeded",
        "maximum context",
        "prompt is too long",
        "prompt exceeds max length",
        "too many tokens",
    ):
        f.code, f.phase = "CONTEXT_LIMIT_EXCEEDED", "provider"
        f.message = _lang_text(lang, "对话内容超过模型的上下文上限", "The conversation exceeded the model's context window.")
        f.suggestion = _lang_text(
            lang,
            "请缩短输入、开启新对话，或使用上下文更大的模型。",
            "Shorten your message, start a new conversation, or switch to a model with a larger context window.",
        )
    elif has("model_not_found", "model not found", "unknown model", "model does not exist") or _MODEL_MISSING_RE.search(text or ""):
        f.code, f.phase = "MODEL_UNAVAILABLE", "provider"
        f.message = _lang_text(lang, "所选模型不存在或当前账号无权使用", "The selected model does not exist or this account cannot access it.")
        f.suggestion = _lang_text(lang, "请检查模型名称和访问权限，或切换模型。", "Verify the model name and permissions, or switch to another model.")
    elif has(
        "upstream unavailable",
        "service unavailable",
        "bad gateway",
        "gateway timeout",
        "http 502",
        "http 503",
        "http 504",
        "status 502",
        "status 503",
        "status 504",
        "status code 502",
        "status code 503",
        "status code 504",
        "overloaded",
        "servers are currently busy",
    ):
        f.code, f.phase = "UPSTREAM_UNAVAILABLE", "provider"
        f.message = _lang_text(lang, "模型服务暂时不可用", "The model provider is temporarily unavailable.")
        f.suggestion = _lang_text(lang, "请稍后再试，或切换模型服务。", "Try again later or switch to another model provider.")
    elif has(
        "connection refused",
        "connection reset",
        "connection closed",
        "network interrupted",
        "network error",
        "network_error",
        "no such host",
        "dial tcp",
        "tls handshake",
        "tls: ",
        "i/o timeout",
        "broken pipe",
        "stream disconnected",
        "econnreset",
        "econnrefused",
        "unexpected eof",
    ):
        f.code, f.phase = "NETWORK_ERROR", "connection"
        f.message = _lang_text(lang, "CLI 与模型服务连接失败或连接中断", "The CLI could not connect to the model provider or the connection dropped.")
        f.suggestion = _lang_text(lang, "请检查模型服务地址、网络与代理配置。", "Check the provider endpoint URL, network, and proxy settings.")
    elif has("exit status"):
        f.code = "CLI_EXIT_NONZERO"
        f.message = _lang_text(lang, "CLI 异常退出，未完成本轮回复", "The CLI exited unexpectedly before finishing the reply.")
    if f.phase == "provider" and 400 <= status <= 599:
        f.status_code = status
    _ = code_buddy_credential
    return f


def classify_assistant_failure_parts(f: Any, err: Any, lang: str | None = None) -> tuple[Any, bool]:
    if lang is None:
        lang = _locale_lang()
    text = _err_text(err)
    head, sep, tail = text.partition("; stderr=")
    c = _classify_text(f, err, head, lang)
    if not assistant_failure_generic(c.code) or not sep or tail == "":
        return c, not assistant_failure_generic(c.code)
    t = _classify_text(f, err, tail, lang)
    if not assistant_failure_generic(t.code):
        return t, False
    return c, False


def _locale_lang() -> str:
    try:
        from hhcortex import locale

        return locale.from_context()
    except Exception:
        return "zh"


def classify_assistant_failure(err: Any, ctx: Any = None, lang: str | None = None) -> Any:
    from hhcortex.domain.models import AssistantFailure

    if lang is None:
        lang = _locale_lang()
    f = AssistantFailure(
        code="GENERATION_FAILED",
        phase="execution",
        message=_lang_text(lang, "AI 助手生成失败，具体原因见诊断信息", "AI assistant generation failed. Check the diagnostics for details."),
        suggestion=_lang_text(
            lang,
            "下载诊断信息交给管理员排查；重试前请检查已执行的操作。",
            "Download the diagnostics for an administrator to review, and check completed actions before retrying.",
        ),
    )
    if err is None:
        return f
    cancelled_ctx = False
    if ctx is not None:
        is_set = getattr(ctx, "is_set", None)
        if callable(is_set):
            try:
                cancelled_ctx = bool(is_set())
            except Exception:
                cancelled_ctx = False
    if _is_timeout(err, ctx):
        f.code = "EXECUTION_TIMEOUT"
        f.message = _lang_text(lang, "生成已取消或超时，请重试", "Generation was canceled or timed out. Try again.")
        return f
    if cancelled_ctx or _is_cancelled(err):
        f.code = "EXECUTION_CANCELLED"
        f.message = _lang_text(lang, "生成已取消或超时，请重试", "Generation was canceled or timed out. Try again.")
        return f
    if assistantCLIMaxTurns(_err_text(err)):
        f.code = "EXECUTION_LIMIT"
        f.message = _lang_text(
            lang,
            "AI 助手已达到执行轮数上限，未能完成回答，请重试",
            "The AI assistant reached the maximum number of turns without completing the answer. Try again.",
        )
        return f
    try:
        from .assistant_engine_cli import AssistantCLIMissingError

        if isinstance(err, AssistantCLIMissingError):
            f.code, f.phase = "CLI_NOT_INSTALLED", "setup"
            f.message = _lang_text(lang, err.message(), err.english())
            if getattr(err, "installable", False):
                f.suggestion = _lang_text(
                    lang,
                    "可在对话中安装此执行器，安装后重新发送。",
                    "Install this executor from the conversation, then resend your message.",
                )
            return f
    except Exception:
        pass
    if "missing result" in _err_text(err).lower() or "did not return a non-empty answer" in _err_text(err).lower():
        f.code, f.phase = "MISSING_RESULT", "protocol"
        f.message = _lang_text(
            lang,
            "AI 助手生成中断，未返回完整回答，请重试",
            "AI assistant generation was interrupted before returning a complete response. Try again.",
        )
        return f
    f, _ = classify_assistant_failure_parts(f, err, lang)
    return f


class DiagnosticAttempt:
    """One CLI invocation attempt attached to a diagnostics collector."""

    def __init__(self, collector: AssistantDiagnosticsCollector, attempt_id: str, user: Any) -> None:
        self.d = collector
        self.id = attempt_id
        self.user = user

    def update(self, fn: Any) -> None:
        self.d.lock.acquire()
        try:
            for attempt in self.d.report.attempts:
                if attempt.id == self.id:
                    fn(attempt)
                    return
        finally:
            self.d.lock.release()

    def phase(self, phase: str) -> None:
        def _set(attempt: Any) -> None:
            attempt.phase = phase

        self.update(_set)

    def configure(self, binary: str, req: Any) -> None:
        from .assistant_diagnostic_environment import configure_attempt

        configure_attempt(self, binary, req)

    def finish(self, err: Any = None) -> None:
        def _finish(attempt: Any) -> None:
            from hhcortex.domain.models import AssistantDiagnosticEvent

            now = _now()
            attempt.finished_at = now
            attempt.status = "completed"
            if _is_cancelled(err) and self.d.reply_committed:
                ev.append_timeline_locked(
                    self.d,
                    AssistantDiagnosticEvent(
                        at=now,
                        source="platform",
                        kind="cli.completed",
                        attempt_id=self.id,
                        phase=attempt.phase,
                        message="回复已提交，平台结束 CLI 进程",
                    ),
                )
                return
            if err is not None:
                attempt.status = "failed"
                attempt.error = ev.sanitize_assistant_diagnostic(_err_text(err), self.user, 4096)
                if len(attempt.error) > 4096:
                    self.d.report.truncated = True
                if _is_cancelled(err):
                    attempt.status = "cancelled"
            ev.append_timeline_locked(
                self.d,
                AssistantDiagnosticEvent(
                    at=now,
                    source="platform",
                    kind="cli." + attempt.status,
                    attempt_id=self.id,
                    phase=attempt.phase,
                    message=attempt.error,
                ),
            )

        self.update(_finish)

    def exited(self, err: Any = None) -> None:
        def _exited(attempt: Any) -> None:
            if err is None:
                attempt.exit_code = 0
                return
            code = getattr(err, "exit_code", None)
            if code is None:
                code = getattr(err, "returncode", None)
            if isinstance(code, int):
                attempt.exit_code = code
                return
            match = re.search(r"exit status (\d+)", str(err))
            if match:
                attempt.exit_code = int(match.group(1))

        self.update(_exited)

    def stderr(self, line: str) -> None:
        if not line:
            line = ""
        raw_line = line
        line = ev.sanitize_assistant_diagnostic(line, self.user, 1024)
        if line.strip() == "":
            return

        def _update(attempt: Any) -> None:
            if len(raw_line) > 1024:
                ev.drop_locked(self.d, "stderrCharacters", len(raw_line) - 1024)
            if len(attempt.first_stderr) < 8:
                attempt.first_stderr.append(line)
            attempt.stderr.append(line)
            if len(attempt.stderr) > 20:
                attempt.stderr = attempt.stderr[1:]
                ev.drop_locked(self.d, "stderrLines", 1)

        self.update(_update)
        try:
            entry = json.loads(raw_line)
        except Exception:
            return
        if not isinstance(entry, dict):
            return
        fields = entry.get("fields") if isinstance(entry.get("fields"), dict) else {}
        message = _s(fields.get("message"))
        sampling_error = _s(fields.get("sampling_error"))
        if entry.get("level") != "ERROR" and sampling_error == "":
            return
        if sampling_error == "" and entry.get("target") == "codex_core::util" and "without active item" in message:
            return
        kind = "cli.stderr.error"
        if sampling_error != "":
            kind = "cli.stderr.sampling_error"
            if message != "":
                message = message + ": " + sampling_error
            else:
                message = sampling_error
        from hhcortex.domain.models import AssistantDiagnosticEvent

        event = AssistantDiagnosticEvent(
            at=_now(),
            kind=kind,
            message=ev.sanitize_assistant_diagnostic(message, self.user, 1024),
        )
        ev.diagnostic_text_metadata(event)
        record = True

        def _check(attempt: Any) -> None:
            nonlocal record
            if attempt.events:
                last = attempt.events[-1]
                record = last.message != event.message or last.request_id != event.request_id

        self.update(_check)
        if record:
            ev.record_event(self, event)

    def protocol(self, line: str) -> None:
        if line is None:
            line = ""
        if len(line.encode("utf-8")) > ev.DIAGNOSTIC_PROTOCOL_LINE_LIMIT:
            def _trunc(_attempt: Any) -> None:
                self.d.report.truncated = True

            self.update(_trunc)
            return
        try:
            raw = json.loads(line)
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        ev.native_metadata(self, raw)
        from hhcortex.domain.models import AssistantDiagnosticEvent

        event = AssistantDiagnosticEvent(at=_now())

        def inspect(v: dict[str, Any], depth: int) -> None:
            if depth > 5:
                return
            for key in ("type", "method"):
                value = v.get(key)
                if isinstance(value, str) and value != "" and any(
                    part in value for part in ("error", "failed", "retry", "warning")
                ):
                    event.kind = ev.sanitize_assistant_diagnostic(value, self.user, 120)
            for key, attr in (
                ("requestId", "request_id"),
                ("request_id", "request_id"),
                ("traceId", "trace_id"),
                ("trace_id", "trace_id"),
                ("errorCode", "code"),
                ("providerErrorCode", "code"),
                ("errorPhase", "phase"),
            ):
                value = v.get(key)
                if isinstance(value, str) and value != "":
                    setattr(event, attr, ev.sanitize_assistant_diagnostic(value, self.user, 160))
            value = v.get("code")
            if isinstance(value, str) and value != "" and event.code == "":
                event.code = ev.sanitize_assistant_diagnostic(value, self.user, 160)
            for key in ("statusCode", "status_code", "httpStatusCode"):
                value = v.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and 100 <= value <= 599:
                    event.status_code = int(value)
            for key in ("retryable", "willRetry"):
                value = v.get(key)
                if isinstance(value, bool):
                    event.retryable = value
            for key in (
                "payload",
                "params",
                "data",
                "error",
                "attribution",
                "turn",
                "codexErrorInfo",
                "httpConnectionFailed",
                "responseStreamDisconnected",
                "responseStreamConnectionFailed",
            ):
                nested = v.get(key)
                if isinstance(nested, dict):
                    if key == "error":
                        event.kind = "provider.error"
                    inspect(nested, depth + 1)
            if event.kind != "":
                for key in ("message", "providerErrorMessage", "error"):
                    value = v.get(key)
                    if isinstance(value, str) and value != "":
                        event.message = ev.sanitize_assistant_diagnostic(value, self.user, 1024)

        inspect(raw, 0)
        ev.diagnostic_text_metadata(event)
        if event.kind == "" and event.request_id == "" and event.trace_id == "" and event.status_code == 0:
            return
        if event.kind == "":
            event.kind = "provider.metadata"
        ev.record_event(self, event)

    def process(self, event: Any) -> None:
        ev.process_event(self, event)

    def recordCLIVersion(self, version: str, source: str) -> None:
        ev.record_cli_version_attempt(self, version, source)

    def tools(self, line: str, events: list[Any]) -> None:
        ev.tools_event(self, line, events)

    def nativeMetadata(self, raw: dict[str, Any]) -> None:
        ev.native_metadata(self, raw)


class AssistantDiagnosticsCollector:
    """Bounded, sanitized evidence collector for one generation."""

    def __init__(self, generation: Any) -> None:
        from hhcortex.domain.models import AssistantDiagnosticEvent, AssistantDiagnostics

        from .assistant_diagnostic_environment import assistant_diagnostic_environment

        started_at = _normalize_time(getattr(generation, "started_at", None))
        environment = assistant_diagnostic_environment()
        self.lock = threading.RLock()
        self.report = AssistantDiagnostics(
            version=2,
            generation_id=str(getattr(generation, "id", "") or ""),
            session_id=str(getattr(generation, "session_id", "") or ""),
            started_at=started_at,
            status=str(getattr(generation, "status", "") or ""),
            environment=environment,
            attempts=[],
        )
        self.sequence = 0
        self.timeline_sequence = 0
        self.tool_sequence = 0
        self.persisted = b""
        self.persisted_at = 0.0
        self.reply_committed = False
        ev.append_timeline_locked(
            self,
            AssistantDiagnosticEvent(
                at=started_at,
                source="platform",
                kind="generation.started",
            ),
        )

    def appendTimelineLocked(self, event: Any) -> None:
        ev.append_timeline_locked(self, event)

    def snapshot(self, generation: Any) -> Any:
        from hhcortex.domain.assistant_diagnostics import analyze_assistant_diagnostics

        with self.lock:
            self.report.status = str(getattr(generation, "status", "") or "")
            self.report.updated_at = _now()
            failure = getattr(generation, "failure", None)
            if failure is not None or self.report.status in ("cancelled", "completed"):
                self.report.failure = failure
            out = copy.deepcopy(self.report)
        analyze_assistant_diagnostics(out)
        return out

    def checkpoint_snapshot(self, generation: Any) -> tuple[Any, bool]:
        report = self.snapshot(generation)
        stable = copy.deepcopy(report)
        stable.updated_at = None
        stable.last_checkpoint_at = None
        raw = json.dumps(stable.to_wire(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(raw).digest()
        with self.lock:
            now = time.time()
            if (
                getattr(generation, "status", "") == "running"
                and digest == self.persisted
                and now - self.persisted_at < ASSISTANT_DIAGNOSTICS_REWRITE_INTERVAL_SECONDS
            ):
                return report, False
            self.persisted = digest
            self.persisted_at = now
            return report, True

    def fail(self, ctx: Any, err: Any, user: Any) -> Any:
        lang = _locale_lang()
        if ctx is not None:
            getter = getattr(ctx, "language", None)
            if callable(getter):
                try:
                    lang = str(getter() or lang)
                except Exception:
                    pass
        f = classify_assistant_failure(err, ctx, lang)
        if f.code == "CONVERSATION_STATE_ERROR":
            f.message = ev.sanitize_assistant_diagnostic(f.message, user, 2048)
        if self is None:
            return localize_assistant_failure(lang, f)
        with self.lock:
            specific = False
            cancelled = False
            if ctx is not None:
                is_set = getattr(ctx, "is_set", None)
                if callable(is_set):
                    try:
                        cancelled = bool(is_set())
                    except Exception:
                        cancelled = False
            if err is not None and not cancelled:
                from hhcortex.domain.models import AssistantFailure

                _, specific = classify_assistant_failure_parts(AssistantFailure(code="GENERATION_FAILED"), err, lang)
            attempts = self.report.attempts
            auth_without_status = specific and f.code == "AUTHENTICATION_FAILED" and f.status_code == 0
            if auth_without_status and attempts:
                attempts = attempts[-1:]
            if auth_without_status or (
                not specific and (assistant_failure_generic(f.code) or f.phase in ("provider", "connection"))
            ):
                candidate, ok = structured_assistant_failure(attempts, lang)
                if ok and (not auth_without_status or candidate.status_code in (401, 403)):
                    f = candidate
            if self.report.attempts and (
                f.code == "AUTHENTICATION_FAILED"
                or (f.code == "PERMISSION_DENIED" and f.status_code == 403)
            ):
                engine = self.report.attempts[-1].engine
                if engine != "codebuddy":
                    try:
                        from .assistant_engine_cli import AssistantCredentialError

                        credential = AssistantCredentialError(engine=engine, status=f.status_code)
                        f.message = credential.message()
                    except Exception:
                        pass
            f = localize_assistant_failure(lang, f)
            self.report.failure = f
            if err is not None:
                self.report.error = ev.sanitize_assistant_diagnostic(_err_text(err), user, 4096)
            from hhcortex.domain.models import AssistantDiagnosticEvent

            ev.append_timeline_locked(
                self,
                AssistantDiagnosticEvent(
                    kind="generation.failed",
                    source="platform",
                    code=f.code,
                    phase=f.phase,
                    message=self.report.error,
                ),
            )
            return f

    def failure_for_message(self, message: str) -> Any:
        if self is None:
            return None
        from hhcortex.domain.models import AssistantFailure

        with self.lock:
            if self.report.failure is None or self.report.failure.message != message:
                self.report.failure = AssistantFailure(
                    code="GENERATION_FAILED",
                    phase="orchestration",
                    message=message,
                    suggestion="下载诊断信息交给管理员排查；重试前请检查已执行的操作。",
                )
            return copy.deepcopy(self.report.failure)

    def termination(self) -> Any:
        if self is None:
            return None
        with self.lock:
            if self.report.termination is None:
                return None
            return copy.deepcopy(self.report.termination)

    def current_attempt_id(self) -> str:
        if self is None:
            return ""
        with self.lock:
            for attempt in reversed(self.report.attempts):
                if attempt.status == "running":
                    return attempt.id
            if self.report.attempts:
                return self.report.attempts[-1].id
            return ""

    def begin(self, engine: str, model: str, resume: bool, user: Any) -> DiagnosticAttempt:
        from hhcortex.domain.models import AssistantCLIAttempt, AssistantDiagnosticEvent

        with self.lock:
            self.sequence += 1
            attempt_id = f"{self.report.generation_id}/{self.sequence}"
            if len(self.report.attempts) >= ASSISTANT_DIAGNOSTICS_ATTEMPT_LIMIT:
                self.report.attempts = self.report.attempts[1:]
                ev.drop_locked(self, "attempts", 1)
            self.report.attempts.append(
                AssistantCLIAttempt(
                    id=attempt_id,
                    engine=engine,
                    model=ev.sanitize_assistant_diagnostic(model or "", user, 200),
                    resume=resume,
                    started_at=_now(),
                    phase="setup",
                    status="running",
                ),
            )
            ev.append_timeline_locked(
                self,
                AssistantDiagnosticEvent(
                    source="platform",
                    kind="cli.preparing",
                    attempt_id=attempt_id,
                    phase="setup",
                ),
            )
            return DiagnosticAttempt(self, attempt_id, user)

    def platform(self, kind: str, message: str, user: Any = None) -> None:
        ev.platform(self, kind, message, user)

    def terminate(self, code: str, message: str, user: Any = None) -> None:
        ev.terminate(self, code, message, user)

    def commit_reply(self) -> None:
        if self is None:
            return
        from hhcortex.domain.models import AssistantDiagnosticEvent

        with self.lock:
            self.reply_committed = True
            now = _now()
            for tool in self.report.tools:
                if tool.source != "cli" or tool.finished_at is not None:
                    continue
                try:
                    from .assistant_stream import assistant_session_tool_name

                    name = assistant_session_tool_name(tool.name)
                except Exception:
                    name = (tool.name or "").strip()
                if name in (
                    SUBMIT_ASSISTANT_REPLY_TOOL,
                    SUBMIT_CLARIFICATION_TOOL,
                    SUBMIT_NOTIFICATION_REPORT_TOOL,
                ):
                    tool.finished_at = now
                    tool.status = "completed"
                    ev.append_timeline_locked(
                        self,
                        AssistantDiagnosticEvent(
                            at=now,
                            source="cli",
                            kind="tool.completed",
                            attempt_id=tool.attempt_id,
                            tool_id=tool.id,
                            tool=tool.name,
                        ),
                    )

    def toolStart(self, source: str, tool_id: str, name: str, parent: str, attempt_id: str, user: Any) -> str:
        return ev.tool_start(self, source, tool_id, name, parent, attempt_id, user)

    def toolEnd(
        self,
        source: str,
        tool_id: str,
        attempt_id: str,
        status: str,
        message: str,
        exit_code: int | None,
        user: Any,
    ) -> None:
        ev.tool_end(self, source, tool_id, attempt_id, status, message, exit_code, user)


def structured_assistant_failure(attempts: list[Any], lang: str | None = None) -> tuple[Any, bool]:
    from hhcortex.domain.models import AssistantFailure

    if lang is None:
        lang = _locale_lang()
    for attempt in reversed(attempts or []):
        candidates = list(attempt.events or [])
        if attempt.first_error is not None:
            candidates = [attempt.first_error, *candidates]
        for event in reversed(candidates):
            if event.kind == "provider.metadata" or not (
                event.status_code >= 400 or "error" in (event.kind or "") or "fail" in (event.kind or "")
            ):
                continue
            text = (event.code + " " + event.message).strip()
            http_failure = 400 <= event.status_code <= 599
            if http_failure:
                text = f"HTTP {event.status_code}: {text}"
            candidate = classify_assistant_failure(_ErrText(text), None, lang)
            if assistant_failure_generic(candidate.code) and http_failure:
                if event.status_code == 404:
                    candidate = classify_assistant_failure(_ErrText("model_not_found"), None, lang)
                    candidate.status_code = event.status_code
                    return candidate, True
                candidate = AssistantFailure(
                    code="PROVIDER_HTTP_ERROR",
                    phase="provider",
                    status_code=event.status_code,
                    message=f"模型服务返回 HTTP {event.status_code}",
                    suggestion="请展开诊断查看服务返回的错误，并核对模型和 API 地址。",
                )
            if not assistant_failure_generic(candidate.code):
                return candidate, True
    return AssistantFailure(), False


class _ErrText(Exception):
    def __init__(self, text: str) -> None:
        self.text = text
        super().__init__(text)

    def __str__(self) -> str:
        return self.text


def newAssistantDiagnosticsCollector(generation: Any) -> AssistantDiagnosticsCollector:
    return AssistantDiagnosticsCollector(generation)


def english_diagnostic_timeline(timeline: list[Any]) -> list[Any]:
    events = [copy.copy(event) for event in (timeline or [])]
    try:
        from hhcortex import locale
    except Exception:
        locale = None
    for event in events:
        if getattr(event, "source", "") != "platform":
            continue
        kind = getattr(event, "kind", "")
        if kind == "mcp.gateway_initialized":
            event.message = "CLI connected to the HHCortex session MCP gateway."
        elif kind == "mcp.tools_listed":
            match = re.match(r"^平台网关返回 (\d+) 个工具（耗时 (\d+)ms）$", getattr(event, "message", "") or "")
            if match:
                event.message = f"The gateway returned {int(match.group(1))} tools in {int(match.group(2))} ms."
        elif locale is not None:
            event.message = locale.translate("en", getattr(event, "message", "") or "")
    return events


englishDiagnosticTimeline = english_diagnostic_timeline


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = _StandaloneAssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class AssistantDiagnosticsMixin:
    """Diagnostics route and collector helpers attached to AssistantHandlers."""

    async def generation_diagnostics(self, request: Any) -> Any:
        from .assistant_native_approval import conversation_scope
        from .assistant_preferences import current_user, repo_call

        user = await current_user(self, request)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录"}, 401)
        path_params = getattr(request, "path_params", {}) or {}
        session_id = str(path_params.get("id", "") or "")
        generation_id = str(path_params.get("generationId", "") or "")
        try:
            owner_id, _shared = await conversation_scope(
                self,
                request,
                session_id,
                "",
                "",
                int(getattr(user, "id", 0) or 0),
            )
        except PermissionError as exc:
            return gh.json_response({"error": str(exc)}, 403)
        report = await repo_call(
            self,
            ("assistant_diagnostics", "AssistantDiagnostics"),
            owner_id,
            session_id,
            generation_id,
            default=None,
        )
        if report is None:
            return gh.json_response({"error": "该轮次没有可用的诊断记录"}, 404)
        report = await _live_diagnostics(self, request, generation_id, report)
        lang = request_language(request)
        if lang == "en":
            report.timeline = english_diagnostic_timeline(report.timeline)
            if report.failure is not None:
                failure = localize_assistant_failure("en", report.failure)
                report.failure = failure
                report.error = failure.message
            try:
                from hhcortex.domain.assistant_diagnostics import analyze_assistant_diagnostics

                analyze_assistant_diagnostics(report, "en")
            except Exception:
                pass
        headers = {"Cache-Control": "no-store"}
        if gh.query(request, "download") == "1":
            data = json.dumps(report.to_wire(), ensure_ascii=False, indent=2)
            headers["Content-Disposition"] = (
                f'attachment; filename="hhcortex-diagnostics-{quote(report.generation_id or generation_id, safe="")}.json"'
            )
            headers["X-Content-Type-Options"] = "nosniff"
            headers["Content-Type"] = "application/json; charset=utf-8"
            return gh.Response(content=data.encode("utf-8"), status_code=200, headers=headers)
        return gh.json_response(report.to_wire(), 200, headers=headers)

    generationDiagnostics = generation_diagnostics


class _StandaloneAssistantHandlers(AssistantDiagnosticsMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


async def _live_diagnostics(handler: Any, request: Any, generation_id: str, fallback: Any) -> Any:
    server = getattr(handler, "server", None)
    maps: list[Any] = []
    if server is not None:
        maps.append(getattr(server, "assistant_live_generations", None))
    maps.append(assistant_live_generations)
    for registry in maps:
        if not isinstance(registry, dict) or generation_id not in registry:
            continue
        live = registry[generation_id]
        diag = getattr(live, "diagnostics", None)
        if callable(diag):
            try:
                value = await gh.await_maybe(diag())
                if value is not None:
                    return value
            except Exception:
                pass
        for attr in ("report", "diagnostics"):
            value = getattr(live, attr, None)
            if value is not None and not callable(value) and hasattr(value, "timeline"):
                return copy.deepcopy(value)
    return fallback


def register_routes(server: Any) -> None:
    server.add_route(
        "GET",
        "/api/assistant/sessions/:id/generations/:generationId/diagnostics",
        _RouteProxy(server, "generation_diagnostics"),
    )


__all__ = [
    "ASSISTANT_DIAGNOSTICS_ATTEMPT_LIMIT",
    "ASSISTANT_DIAGNOSTICS_REWRITE_INTERVAL_SECONDS",
    "AssistantDiagnosticsCollector",
    "AssistantDiagnosticsMixin",
    "DiagnosticAttempt",
    "assistant_diagnostics_from",
    "assistant_failure_generic",
    "assistant_live_generations",
    "classify_assistant_failure",
    "classify_assistant_failure_parts",
    "english_diagnostic_timeline",
    "register_routes",
    "structured_assistant_failure",
    "with_assistant_diagnostics",
]