"""Verbose knowledge connector debug logging helpers."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from hhcortex.domain import models as domain_models

from .connector import CallResult, ConnectorSpec, SourceScope, truncate_runes
from .crypto import redact_secrets

DEBUG_PAYLOAD_MAX_RUNES = 2000

logger = logging.getLogger("hhcortex.knowledge")


def _go_parse_bool(raw: str) -> bool | None:
    if raw in ("1", "t", "T", "TRUE", "true", "True"):
        return True
    if raw in ("0", "f", "F", "FALSE", "false", "False"):
        return False
    return None


def debug_enabled() -> bool:
    for key in ("HHCORTEX_KNOWLEDGE_DEBUG", "AGENTFLOW_KNOWLEDGE_DEBUG"):
        raw = (os.environ.get(key) or "").strip()
        if not raw:
            continue
        parsed = _go_parse_bool(raw)
        if parsed is not None:
            return parsed
    return False


def sanitize_for_log(v: Any, secret: domain_models.KnowledgeConnectorSecret, max_runes: int) -> str:
    if isinstance(v, str):
        raw = v
    else:
        try:
            from .connector_common import go_json_marshal

            raw = go_json_marshal(v, sort_keys=True)
        except Exception:
            raw = "{}"
    raw = redact_secrets(raw, secret)
    if max_runes <= 0:
        max_runes = DEBUG_PAYLOAD_MAX_RUNES
    return truncate_runes(raw.strip(), max_runes)


def log_knowledge_mcp_tools(
    spec: ConnectorSpec, raw_count: int, allowed_count: int, blocked: list[str], err: Exception | None
) -> None:
    if err is not None:
        logger.info(
            'knowledge-mcp-tools connector=%s type=%s user=%d ok=false err=%s',
            spec.id,
            spec.type,
            spec.owner_user_id,
            json.dumps(redact_secrets(err.__str__(), spec.secret), ensure_ascii=False),
        )
        return
    if blocked or allowed_count == 0 or debug_enabled():
        logger.info(
            'knowledge-mcp-tools connector=%s type=%s user=%d ok=true raw=%d allowed=%d blocked="%s"',
            spec.id,
            spec.type,
            spec.owner_user_id,
            raw_count,
            allowed_count,
            ",".join(blocked),
        )


def log_knowledge_debug_call(
    spec: ConnectorSpec,
    origin: str,
    tool: str,
    scope: SourceScope,
    args: dict[str, Any],
    res: CallResult,
    call_err: Exception | None,
) -> None:
    if not debug_enabled():
        return
    req_text = sanitize_for_log(args, spec.secret, 800)
    if call_err is not None:
        logger.info(
            "knowledge-debug-call connector=%s type=%s user=%d origin=%s tool=%s scope=%s:%s latency=%dms "
            'ok=false req=%s err="%s"',
            spec.id,
            spec.type,
            spec.owner_user_id,
            origin,
            tool,
            scope.mode,
            ",".join(scope.sources),
            res.latency_ms,
            req_text,
            redact_secrets(str(call_err), spec.secret),
        )
        return
    resp_text = sanitize_for_log(res.text, spec.secret, DEBUG_PAYLOAD_MAX_RUNES)
    logger.info(
        "knowledge-debug-call connector=%s type=%s user=%d origin=%s tool=%s scope=%s:%s latency=%dms "
        "ok=true status=%s hits=%d evidences=%d req=%s resp=%s",
        spec.id,
        spec.type,
        spec.owner_user_id,
        origin,
        tool,
        scope.mode,
        ",".join(scope.sources),
        res.latency_ms,
        res.status,
        res.hits,
        len(res.evidences),
        req_text,
        resp_text,
    )


__all__ = [
    "DEBUG_PAYLOAD_MAX_RUNES",
    "debug_enabled",
    "log_knowledge_debug_call",
    "log_knowledge_mcp_tools",
    "sanitize_for_log",
]