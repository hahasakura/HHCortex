"""Notification delivery services."""

from __future__ import annotations

from .provider import (
    AUTH_URL,
    CLIProvider,
    NotificationContentLengthError,
    NotificationError,
    Provider,
    ProviderError,
    failure,
    wecom_cli_env,
    wecom_result_code,
)
from .push import (
    PUSH_IDEMPOTENCY_WINDOW_SECONDS,
    PUSH_IDEMPOTENCY_WINDOW_US,
    PushTargetError,
    notification_backoff,
    plain_notification_text,
    push_channel,
)
from .report import (
    ERR_REPORT_CLI,
    ERR_REPORT_CREDENTIALS,
    ERR_REPORT_FORMAT,
    ERR_REPORT_MODEL,
    ReportError,
    ReportGenerator,
    generate_report,
    render_ai_report,
    report_failure_reason,
    report_prompt,
)
from .service import (
    ERR_NOTIFICATION_EXPIRED,
    NotificationExpiredError,
    Service,
    bot_workers_enabled,
    classify_provider_send,
    random_token,
    waiting_node_stale,
)

__all__ = [
    "AUTH_URL",
    "ERR_NOTIFICATION_EXPIRED",
    "ERR_REPORT_CLI",
    "ERR_REPORT_CREDENTIALS",
    "ERR_REPORT_FORMAT",
    "ERR_REPORT_MODEL",
    "PUSH_IDEMPOTENCY_WINDOW_SECONDS",
    "PUSH_IDEMPOTENCY_WINDOW_US",
    "CLIProvider",
    "NotificationContentLengthError",
    "NotificationError",
    "NotificationExpiredError",
    "Provider",
    "ProviderError",
    "PushTargetError",
    "ReportError",
    "ReportGenerator",
    "Service",
    "bot_workers_enabled",
    "classify_provider_send",
    "failure",
    "generate_report",
    "notification_backoff",
    "plain_notification_text",
    "push_channel",
    "random_token",
    "render_ai_report",
    "report_failure_reason",
    "report_prompt",
    "waiting_node_stale",
    "wecom_cli_env",
    "wecom_result_code",
]