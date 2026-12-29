"""Assistant generation failure classification."""

from __future__ import annotations

import errno
import json
import re
from typing import Any

from .language import request_language

ERR_ASSISTANT_MISSING_RESULT = "CLI did not return a non-empty answer in type=result"
ERR_ASSISTANT_EXECUTION_UNAVAILABLE = "conversation execution machine unavailable"
ERR_ASSISTANT_RUNNER_ACCESS_REVOKED = "当前无法使用会话绑定的执行机器，请新建对话或联系机器绑定人恢复共享"
ASSISTANT_GENERATION_FAILED_MESSAGE = "AI 助手生成失败，请稍后重试"

ASSISTANT_QUOTA_WORDING = (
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
ASSISTANT_MODEL_MISSING_RE = re.compile(
    r"(?i)\bmodel\s+[`'\"]?[^\s`'\"]*[`'\"]?\s*(?:does not exist|not found|is not available)"
)


def _lang_text(request: Any, zh: str, en: str) -> str:
    lang = "zh"
    if isinstance(request, str):
        lang = request
    elif request is not None:
        try:
            lang = request_language(request)
        except Exception:
            lang = "zh"
    return en if lang == "en" else zh


def assistant_cli_max_turns(text: str) -> bool:
    text = (text or "").strip().lower()
    return text.startswith("max turns (") and text.endswith(") exceeded")


def assistant_cli_stream_failure(line: str) -> Exception | None:
    try:
        event = json.loads(line)
    except Exception:
        return None
    if not isinstance(event, dict):
        return None
    event_type = event.get("type", "")
    if event_type == "assistant":
        message = event.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and assistant_cli_max_turns(str(block.get("text", "") or "")):
                    return _max_turns_error()
    if event_type == "error":
        raw_error = event.get("error")
        message = ""
        if isinstance(raw_error, str):
            message = raw_error
        elif isinstance(raw_error, dict):
            message = str(raw_error.get("message", "") or "")
        if assistant_cli_max_turns(message):
            return _max_turns_error()
        if message.strip():
            return RuntimeError(message)
    return None


def _max_turns_error() -> Exception:
    try:
        from hhcortex.runtime.runner import MaxTurnsError

        return MaxTurnsError("executor reached max turns")
    except Exception:
        return RuntimeError("max turns exceeded")


def _failure(
    code: str = "GENERATION_FAILED",
    phase: str = "execution",
    message: str = "",
    suggestion: str = "",
    status_code: int = 0,
) -> Any:
    try:
        from hhcortex.domain.models import AssistantFailure

        return AssistantFailure(code=code, phase=phase, message=message, suggestion=suggestion, status_code=status_code)
    except Exception:
        return {
            "code": code,
            "phase": phase,
            "message": message,
            "suggestion": suggestion,
            "statusCode": status_code,
        }


def _field(failure: Any, name: str, default: Any = None) -> Any:
    if isinstance(failure, dict):
        if name in failure:
            return failure[name]
        camel = name.split("_")[0] + "".join(p.title() for p in name.split("_")[1:])
        return failure.get(camel, default)
    return getattr(failure, name, default)


def _set(failure: Any, name: str, value: Any) -> None:
    if isinstance(failure, dict):
        camel = name.split("_")[0] + "".join(p.title() for p in name.split("_")[1:])
        failure[name] = value
        failure[camel] = value
    else:
        setattr(failure, name, value)


def _lang_or_request(request: Any) -> Any:
    return request


def assistant_http_status_text(text: str) -> int:
    try:
        from .assistant_engine_cli import assistant_http_status

        return int(assistant_http_status(text))
    except Exception:
        return 0


def assistant_failure_generic(code: str) -> bool:
    return code in ("GENERATION_FAILED", "CLI_EXIT_NONZERO", "MISSING_RESULT")


def assistant_quota_exceeded(failure: Any, request: Any) -> Any:
    _set(failure, "code", "QUOTA_EXCEEDED")
    _set(failure, "phase", "provider")
    _set(
        failure,
        "message",
        _lang_text(request, "模型服务额度不足，无法继续生成", "Model provider quota is exhausted; generation cannot continue."),
    )
    _set(
        failure,
        "suggestion",
        _lang_text(request, "请检查模型服务的余额或额度。", "Check your model provider balance or quota."),
    )
    return failure


def _is_instance(err: BaseException, name: str) -> bool:
    for cls in type(err).__mro__:
        if cls.__name__ == name:
            return True
    return False


def _error_text(err: BaseException) -> str:
    return str(err)


def classify_assistant_failure_text(failure: Any, err: BaseException, text: str, request: Any = None) -> Any:
    try:
        from .assistant_engine_cli import AssistantCredentialError
    except Exception:
        AssistantCredentialError = ()  # type: ignore[assignment]
    if isinstance(err, AssistantCredentialError):
        _set(failure, "code", "AUTHENTICATION_FAILED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, str(err), err.english()))
        _set(failure, "status_code", getattr(err, "status", 0) or 0)
        _set(failure, "suggestion", _lang_text(request, "请检查所用 CLI 的 API Key 和 Base URL。", "Check the CLI's API key and Base URL."))
        if getattr(err, "status", 0) == 403:
            _set(failure, "code", "PERMISSION_DENIED")
            _set(
                failure,
                "suggestion",
                _lang_text(
                    request,
                    "请向模型服务管理员确认该账号的项目和模型授权。",
                    "Confirm project and model permissions for this account with your model provider administrator.",
                ),
            )
        return failure
    status = assistant_http_status_text(text)
    code_buddy_credential = isinstance(err, AssistantCredentialError) and getattr(err, "engine", "") == "codebuddy"
    message = text.lower()
    has = lambda *parts: any(p in message for p in parts)
    if status == 402:
        _set(failure, "code", "QUOTA_EXCEEDED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "模型服务要求付款（HTTP 402）", "Model provider requires payment (HTTP 402)."))
        _set(failure, "suggestion", _lang_text(request, "请检查模型服务账户的余额和计费状态。", "Check your model provider account balance and billing status."))
        if has("insufficient balance", "insufficient_balance", "余额不足"):
            _set(failure, "message", _lang_text(request, "模型服务账户余额不足（HTTP 402）", "Model provider account balance is insufficient (HTTP 402)."))
    elif has("本机登录态"):
        _set(failure, "code", "RUNNER_LOGIN_REQUIRED")
        _set(failure, "phase", "setup")
        _set(failure, "message", _lang_text(request, "执行机器上的 CLI 本机登录态不可用，请检查执行机器上的 CLI 登录", "The CLI sign-in on the runner is unavailable. Check the CLI sign-in on that runner."))
        _set(failure, "suggestion", _lang_text(request, "请在运行 Runner 的系统账户下检查 CLI 登录，或切换到个人凭证。", "Check the CLI sign-in under the runner's system user, or switch to personal credentials."))
    elif has("执行机器需升级至"):
        _set(failure, "code", "EXECUTION_MACHINE_UPDATE_REQUIRED")
        _set(failure, "phase", "setup")
        _set(failure, "message", _lang_text(request, "执行机器版本过低，请升级 Runner 后重试", "The runner version is too old. Upgrade the runner and retry."))
        _set(failure, "suggestion", _lang_text(request, "请升级执行机器上的 Runner 后重试。", "Upgrade the runner on the machine and retry."))
    elif has("执行机器未安装 cli"):
        _set(failure, "code", "EXECUTION_MACHINE_CLI_MISSING")
        _set(failure, "phase", "setup")
        _set(failure, "message", _lang_text(request, "执行机器未安装当前对话所选的 CLI", "The runner does not have the selected CLI installed."))
        _set(failure, "suggestion", _lang_text(request, "请在执行机器上安装该 CLI 并重启 Runner，或切换到这台机器已安装的执行器，或改用其他执行机器。", "Install the CLI on the runner and restart it, switch to an executor installed on that machine, or pick another runner."))
    elif has(*ASSISTANT_QUOTA_WORDING):
        assistant_quota_exceeded(failure, request)
    elif has("rate limit", "rate_limit", "too many requests", "http 429", "status 429", "status code 429", "status=429"):
        _set(failure, "code", "RATE_LIMITED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "模型服务请求过于频繁（429）", "Model provider rate limit reached (HTTP 429)."))
        _set(failure, "suggestion", _lang_text(request, "请稍后再试，或检查模型服务的限流配置。", "Try again later or check your model provider's rate limits."))
    elif status == 403:
        _set(failure, "code", "PERMISSION_DENIED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "模型服务拒绝访问（HTTP 403）", "Model provider denied access (HTTP 403)."))
        _set(failure, "suggestion", _lang_text(request, "请检查 API Key 的权限及模型访问范围。", "Check the API key's permissions and allowed models."))
        if code_buddy_credential:
            _set(failure, "message", _lang_text(request, str(err), err.english()))
    elif has("unauthorized", "invalid api key", "invalid_api_key", "invalid token", "api key expired", "invalid credential", "authentication_error") or status == 401:
        _set(failure, "code", "AUTHENTICATION_FAILED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "模型服务凭据无效或已过期，请检查个人配置后重试", "Model provider credentials are invalid or expired. Check your settings and retry."))
        _set(failure, "suggestion", _lang_text(request, "请检查所用 CLI 的 API Key 和 Base URL。", "Check the CLI's API key and Base URL."))
        if code_buddy_credential:
            _set(failure, "message", _lang_text(request, str(err), err.english()))
    elif has("payment required"):
        assistant_quota_exceeded(failure, request)
    elif has("forbidden"):
        _set(failure, "code", "PERMISSION_DENIED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "模型服务拒绝访问", "Model provider denied access."))
        _set(failure, "suggestion", _lang_text(request, "请检查 API Key 的权限及模型访问范围。", "Check the API key's permissions and allowed models."))
    elif has("context_length", "context window", "context_window_exceeded", "maximum context", "prompt is too long", "prompt exceeds max length", "too many tokens"):
        _set(failure, "code", "CONTEXT_LIMIT_EXCEEDED")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "对话内容超过模型的上下文上限", "The conversation exceeded the model's context window."))
        _set(failure, "suggestion", _lang_text(request, "请缩短输入、开启新对话，或使用上下文更大的模型。", "Shorten your message, start a new conversation, or switch to a model with a larger context window."))
    elif has("model_not_found", "model not found", "unknown model", "model does not exist") or ASSISTANT_MODEL_MISSING_RE.search(text):
        _set(failure, "code", "MODEL_UNAVAILABLE")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "所选模型不存在或当前账号无权使用", "The selected model does not exist or this account cannot access it."))
        _set(failure, "suggestion", _lang_text(request, "请检查模型名称和访问权限，或切换模型。", "Verify the model name and permissions, or switch to another model."))
    elif has("upstream unavailable", "service unavailable", "bad gateway", "gateway timeout", "http 502", "http 503", "http 504", "status 502", "status 503", "status 504", "status code 502", "status code 503", "status code 504", "overloaded", "servers are currently busy"):
        _set(failure, "code", "UPSTREAM_UNAVAILABLE")
        _set(failure, "phase", "provider")
        _set(failure, "message", _lang_text(request, "模型服务暂时不可用", "The model provider is temporarily unavailable."))
        _set(failure, "suggestion", _lang_text(request, "请稍后再试，或切换模型服务。", "Try again later or switch to another model provider."))
    elif has("connection refused", "connection reset", "connection closed", "network interrupted", "network error", "network_error", "no such host", "dial tcp", "tls handshake", "tls: ", "i/o timeout", "broken pipe", "stream disconnected", "econnreset", "econnrefused", "unexpected eof"):
        _set(failure, "code", "NETWORK_ERROR")
        _set(failure, "phase", "connection")
        _set(failure, "message", _lang_text(request, "CLI 与模型服务连接失败或连接中断", "The CLI could not connect to the model provider or the connection dropped."))
        _set(failure, "suggestion", _lang_text(request, "请检查模型服务地址、网络与代理配置。", "Check the provider endpoint URL, network, and proxy settings."))
    else:
        if has("exit status") or isinstance(err, SystemExit):
            _set(failure, "code", "CLI_EXIT_NONZERO")
            _set(failure, "message", _lang_text(request, "CLI 异常退出，未完成本轮回复", "The CLI exited unexpectedly before finishing the reply."))
        elif isinstance(err, OSError) and getattr(err, "errno", None) == errno.ENOENT:
            _set(failure, "code", "CLI_START_FAILED")
            _set(failure, "phase", "setup")
            _set(failure, "message", _lang_text(request, "CLI 启动或初始化失败", "Could not start or initialize the CLI."))
            _set(failure, "suggestion", _lang_text(request, "请管理员检查 CLI 的安装、目录与文件权限。", "Ask an administrator to check the CLI installation, directory, and file permissions."))
        elif _error_text(err) == ERR_ASSISTANT_MISSING_RESULT:
            _set(failure, "code", "MISSING_RESULT")
            _set(failure, "phase", "protocol")
            _set(failure, "message", _lang_text(request, "AI 助手生成中断，未返回完整回答，请重试", "AI assistant generation was interrupted before returning a complete response. Try again."))
    if _field(failure, "phase") == "provider" and 400 <= status <= 599:
        _set(failure, "status_code", status)
    return failure


def classify_assistant_failure_parts(failure: Any, err: BaseException, request: Any = None) -> tuple[Any, bool]:
    text = _error_text(err)
    head, _, tail = text.partition("; stderr=")
    classified = classify_assistant_failure_text(failure, err, head, request)
    if not assistant_failure_generic(str(_field(classified, "code") or "")) or not tail:
        return classified, not assistant_failure_generic(str(_field(classified, "code") or ""))
    fallback = classify_assistant_failure_text(failure, err, tail, request)
    if not assistant_failure_generic(str(_field(fallback, "code") or "")):
        return fallback, False
    return classified, False


def classify_assistant_failure(err: BaseException | None, request: Any = None, ctx_err: str = "") -> Any:
    failure = _failure(
        code="GENERATION_FAILED",
        phase="execution",
        message=_lang_text(
            request,
            "AI 助手生成失败，具体原因见诊断信息",
            "AI assistant generation failed. Check the diagnostics for details.",
        ),
        suggestion=_lang_text(
            request,
            "下载诊断信息交给管理员排查；重试前请检查已执行的操作。",
            "Download the diagnostics for an administrator to review, and check completed actions before retrying.",
        ),
    )
    if err is None:
        return failure
    text = _error_text(err)
    if ctx_err == "deadline" or _is_instance(err, "TimeoutError"):
        _set(failure, "code", "EXECUTION_TIMEOUT")
        _set(failure, "message", _lang_text(request, "生成已取消或超时，请重试", "Generation was canceled or timed out. Try again."))
        return failure
    if ctx_err == "canceled" or _is_instance(err, "CancelledError"):
        _set(failure, "code", "EXECUTION_CANCELLED")
        _set(failure, "message", _lang_text(request, "生成已取消或超时，请重试", "Generation was canceled or timed out. Try again."))
        return failure
    if _is_instance(err, "MaxTurnsError") or assistant_cli_max_turns(text):
        _set(failure, "code", "EXECUTION_LIMIT")
        _set(
            failure,
            "message",
            _lang_text(
                request,
                "AI 助手已达到执行轮数上限，未能完成回答，请重试",
                "The AI assistant reached the maximum number of turns without completing the answer. Try again.",
            ),
        )
        return failure
    if _is_instance(err, "AssistantNativeBusyError"):
        _set(failure, "code", "SHARED_SESSION_BUSY")
        _set(failure, "phase", "setup")
        _set(
            failure,
            "message",
            _lang_text(
                request,
                "共享会话正在另一进程中生成，请稍后重试",
                "Another request is already running in this conversation.",
            ),
        )
        _set(
            failure,
            "suggestion",
            _lang_text(
                request,
                "等待正在执行的请求结束后再发送消息。",
                "Wait for the active request to finish before sending another message.",
            ),
        )
        return failure
    if _is_instance(err, "ConversationStateError"):
        _set(failure, "code", "CONVERSATION_STATE_ERROR")
        _set(failure, "phase", "setup")
        _set(failure, "message", text)
        _set(failure, "suggestion", _lang_text(request, "请联系管理员检查提示中的会话路径。", "Ask an administrator to check the conversation path reported in the error."))
        return failure
    if text == ERR_ASSISTANT_RUNNER_ACCESS_REVOKED:
        _set(failure, "code", "EXECUTION_MACHINE_ACCESS_REVOKED")
        _set(failure, "phase", "setup")
        _set(failure, "suggestion", "")
        _set(failure, "message", _lang_text(request, text, "The runner bound to this conversation is no longer accessible. Start a new conversation or ask its owner to restore sharing."))
        return failure
    if text == ERR_ASSISTANT_EXECUTION_UNAVAILABLE:
        _set(failure, "code", "EXECUTION_MACHINE_UNAVAILABLE")
        _set(failure, "phase", "setup")
        _set(failure, "message", _lang_text(request, "会话绑定的执行机器暂不可用，请等待原机器恢复后重试", "The runner bound to this conversation is temporarily unavailable. Wait for it to come back online and retry."))
        _set(failure, "suggestion", _lang_text(request, "会话已固定在原执行机器上，请确认该 Runner 在线后再重试。", "This conversation is pinned to its original runner. Make sure the runner is online before retrying."))
        return failure
    try:
        from .assistant_engine_cli import AssistantCLIMissingError

        if isinstance(err, AssistantCLIMissingError):
            _set(failure, "code", "CLI_NOT_INSTALLED")
            _set(failure, "phase", "setup")
            _set(failure, "message", _lang_text(request, err.message(), err.english()))
            try:
                from .assistant_engine_cli import on_demand_installable

                if on_demand_installable(err.engine):
                    _set(failure, "suggestion", _lang_text(request, "可在对话中安装此执行器，安装后重新发送。", "Install this executor from the conversation, then resend your message."))
            except Exception:
                pass
            return failure
    except Exception:
        pass
    failure, _ = classify_assistant_failure_parts(failure, err, request)
    return failure


def assistant_generation_failure(err: BaseException | None, request: Any = None, ctx_err: str = "") -> tuple[int, str]:
    failure = classify_assistant_failure(err, request, ctx_err)
    code = str(_field(failure, "code") or "")
    status = 502
    if code == "EXECUTION_MACHINE_ACCESS_REVOKED":
        status = 403
    elif code == "SHARED_SESSION_BUSY":
        status = 409
    elif code == "CONVERSATION_STATE_ERROR":
        status = 500
    elif code in ("EXECUTION_MACHINE_UNAVAILABLE", "WORKSPACE_BOUND_ELSEWHERE", "WORKSPACE_REBOUND"):
        status = 503
    elif code in ("EXECUTION_CANCELLED", "EXECUTION_TIMEOUT"):
        status = 504
    return status, str(_field(failure, "message") or "")


class AssistantFailureMixin:
    """Failure classification helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes in this helper module."""


__all__ = [
    "ASSISTANT_GENERATION_FAILED_MESSAGE",
    "ERR_ASSISTANT_EXECUTION_UNAVAILABLE",
    "ERR_ASSISTANT_MISSING_RESULT",
    "ERR_ASSISTANT_RUNNER_ACCESS_REVOKED",
    "AssistantFailureMixin",
    "assistant_cli_max_turns",
    "assistant_cli_stream_failure",
    "assistant_failure_generic",
    "assistant_generation_failure",
    "classify_assistant_failure",
    "classify_assistant_failure_parts",
    "classify_assistant_failure_text",
    "register_routes",
]