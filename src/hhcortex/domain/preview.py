"""Run preview contract, preview metadata and session helpers."""

from __future__ import annotations

import datetime as dt
from urllib.parse import urlsplit, urlunsplit

from .constants import (
    PreviewArchiving,
    PreviewBuildExecutor,
    PreviewDefaultModel,
    PreviewDefaultSource,
    PreviewKindStatic,
    PreviewMaxRetentionSec,
    PreviewPending,
    PreviewReady,
)
from .models import PreviewContract, PreviewSession, RunPreview
from .user import DomainError


class InvalidPreviewBackendURLError(DomainError):
    """preview backendUrl must be an http(s) URL without credentials"""


ErrInvalidPreviewBackendURL = InvalidPreviewBackendURLError(
    "preview backendUrl must be an http(s) URL without credentials"
)


def preview_id(run_id: str) -> str:
    value = (run_id or "").strip()
    if value == "":
        return "preview"
    return "preview-" + value


def preview_contract_static(contract: PreviewContract | None) -> bool:
    if contract is None or not contract.enabled:
        return False
    kind = (contract.kind or "").strip()
    return kind == "" or kind.casefold() == PreviewKindStatic.casefold()


def preview_contract_index(contract: PreviewContract | None) -> str:
    if contract is None:
        return "index.html"
    name = (contract.index_file or "").strip()
    if name != "":
        return name
    return "index.html"


def preview_contract_kind_or_static(contract: PreviewContract | None) -> str:
    if contract is None:
        return PreviewKindStatic
    kind = (contract.kind or "").strip()
    if kind == "":
        return PreviewKindStatic
    return kind


def preview_contract_source_or_dist(contract: PreviewContract | None) -> str:
    if contract is None:
        return PreviewDefaultSource
    value = (contract.source_path or "").strip()
    if value != "":
        return value.replace("\\", "/").strip("/")
    return PreviewDefaultSource


def preview_contract_selected_executor_id(contract: PreviewContract | None) -> str:
    if contract is None:
        return ""
    ident = (contract.executor_id or "").strip()
    if ident != "":
        return ident
    model = (contract.model or "").strip()
    if model != "" and model != PreviewDefaultModel and model != "default-model":
        return PreviewBuildExecutor
    return ""


def preview_contract_model_or_default(contract: PreviewContract | None) -> str:
    if contract is None:
        return PreviewDefaultModel
    model = (contract.model or "").strip()
    if model != "":
        return model
    return PreviewDefaultModel


def preview_contract_retention(contract: PreviewContract | None) -> dt.timedelta:
    if contract is None:
        return dt.timedelta(seconds=PreviewMaxRetentionSec)
    sec = contract.retention_sec
    if sec <= 0 or sec > PreviewMaxRetentionSec:
        sec = PreviewMaxRetentionSec
    return dt.timedelta(seconds=sec)


def preview_contract_entry_rel(contract: PreviewContract | None) -> str:
    return (preview_contract_source_or_dist(contract) + "/" + preview_contract_index(contract)).strip("/")


def preview_contract_normalize(contract: PreviewContract | None) -> None:
    if contract is None or not contract.enabled:
        return
    contract.kind = preview_contract_kind_or_static(contract)
    contract.executor_id = preview_contract_selected_executor_id(contract)
    if contract.executor_id == "":
        contract.model = ""
    else:
        contract.model = preview_contract_model_or_default(contract)
    contract.source_path = preview_contract_source_or_dist(contract)
    contract.index_file = preview_contract_index(contract)
    if contract.retention_sec <= 0 or contract.retention_sec > PreviewMaxRetentionSec:
        contract.retention_sec = PreviewMaxRetentionSec


def preview_contract_validate(contract: PreviewContract | None) -> None:
    if contract is None or not contract.enabled:
        return
    preview_contract_normalize(contract)
    if not preview_contract_static(contract):
        raise DomainError("frontend preview currently supports static sites only")
    if ".." in contract.source_path or contract.source_path.startswith("/"):
        from hhcortex.gofmt import go_quote

        raise DomainError(f"frontend preview sourcePath {go_quote(contract.source_path)} is invalid")


def is_preview_build_node(node_id: str) -> bool:
    return (node_id or "").strip() == "af-preview-build"


def is_preview_build_agent(agent_id: str) -> bool:
    value = (agent_id or "").strip()
    return value in ("af-preview-builder", "af-preview-build")


def normalize_preview_backend_url(raw: str) -> str:
    value = (raw or "").strip()
    if value == "":
        return ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ErrInvalidPreviewBackendURL
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ErrInvalidPreviewBackendURL from exc
    if (
        parts.netloc == ""
        or parts.hostname in (None, "")
        or "@" in parts.netloc
        or parts.username is not None
        or parts.password is not None
        or parts.scheme not in ("http", "https")
    ):
        raise ErrInvalidPreviewBackendURL
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def run_preview_active_hold(preview: RunPreview) -> bool:
    return preview.status in (PreviewPending, PreviewArchiving)


def run_preview_serveable(preview: RunPreview) -> bool:
    return preview.status == PreviewReady and (preview.storage_key or "").strip() != ""


def _is_zero_time(value: dt.datetime | None) -> bool:
    return value is None or value.year <= 1


def preview_session_live(session: PreviewSession, now: dt.datetime) -> bool:
    if not _is_zero_time(session.revoked_at):
        return False
    if _is_zero_time(session.expires_at):
        return True
    expires = session.expires_at
    if now.tzinfo is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=dt.UTC)
        now = now.astimezone(dt.UTC)
    elif now.tzinfo is None and expires.tzinfo is not None:
        now = now.replace(tzinfo=dt.UTC)
        expires = expires.astimezone(dt.UTC)
    return not expires < now


__all__ = [
    "ErrInvalidPreviewBackendURL",
    "InvalidPreviewBackendURLError",
    "is_preview_build_agent",
    "is_preview_build_node",
    "normalize_preview_backend_url",
    "preview_contract_entry_rel",
    "preview_contract_index",
    "preview_contract_kind_or_static",
    "preview_contract_model_or_default",
    "preview_contract_normalize",
    "preview_contract_retention",
    "preview_contract_selected_executor_id",
    "preview_contract_source_or_dist",
    "preview_contract_static",
    "preview_contract_validate",
    "preview_id",
    "preview_session_live",
    "run_preview_active_hold",
    "run_preview_serveable",
]