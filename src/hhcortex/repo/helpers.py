"""Store-level helpers shared by handlers."""

from __future__ import annotations

from typing import Any

from hhcortex.domain import models


def issue_bound_to_tracker(issue: models.Issue) -> bool:
    """Whether a requirement still points at its tracker ticket."""
    if issue.source not in ("gongfeng", "tapd"):
        return False
    if issue.external_ref is None:
        return False
    return (issue.external_ref.external_id or "").strip() != "" or issue.external_ref.external_iid != 0


def restore_tracker_binding(issue: models.Issue, existing: models.Issue) -> None:
    """Fill Source/ExternalRef from a still-bound snapshot or a stable local id."""
    if issue_bound_to_tracker(issue):
        return
    if issue_bound_to_tracker(existing):
        issue.source = existing.source
        issue.external_ref = existing.external_ref
        if not (issue.id or "").strip():
            issue.id = existing.id
        return
    issue_id = (issue.id or "").strip()
    if not issue_id:
        issue_id = (existing.id or "").strip()
        issue.id = issue_id
    external_id = issue_id.removeprefix("tapd-")
    if external_id != issue_id and external_id.strip():
        issue.source = "tapd"
        ref = models.ExternalRef(source="tapd", external_id=external_id, external_type="story")
        if existing.external_ref is not None:
            ref.external_url = existing.external_ref.external_url
            ref.external_state = existing.external_ref.external_state
        issue.external_ref = ref
        return
    _, iid = parse_stored_gongfeng_issue_id(issue_id)
    if iid > 0:
        issue.source = "gongfeng"
        if existing.external_ref is not None:
            issue.external_ref = existing.external_ref
            return
        issue.external_ref = models.ExternalRef(
            source="gongfeng", external_iid=iid, external_type="issue"
        )


def parse_stored_gongfeng_issue_id(issue_id: str) -> tuple[str, int]:
    """Split ``gf-<repo>-<iid>`` into its repository and numeric ticket."""
    raw = (issue_id or "").strip()
    body = raw.removeprefix("gf-")
    if body == "" or body == raw:
        return "", 0
    index = body.rfind("-")
    if index <= 0:
        return "", 0
    tail = body[index + 1 :]
    if not tail.isascii() or not tail.isdigit():
        return "", 0
    number = int(tail)
    if number <= 0:
        return "", 0
    return body[:index], number


def storage_info(dialect: str) -> dict[str, Any]:
    return {
        "driver": dialect,
        "database": True,
        "note": (
            "所有状态都在 MySQL：项目、Issue、LOOP、运行记录、助手对话和定时任务都直接读写数据库。"
        ),
    }


__all__ = [
    "issue_bound_to_tracker",
    "parse_stored_gongfeng_issue_id",
    "restore_tracker_binding",
    "storage_info",
]