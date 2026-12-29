"""Sidebar requirement identity lookup.

Kept in its own module so ``IssuesRepo`` can attach :class:`IssueSidebarMixin`
without importing the assistant metadata module (which depends on
``assistant.py``).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from ._rows import row_int, row_str

logger = logging.getLogger(__name__)

SIDEBAR_BATCH_SIZE = 500


@dataclass
class SidebarIssue:
    """Requirement identity shown next to a run."""

    number: int = 0
    title: str = ""


async def issue_sidebar_identities(
    engine: AsyncEngine, issue_ids: Sequence[str]
) -> dict[str, SidebarIssue]:
    """Load only the requirement number and title, never description/comments."""
    out: dict[str, SidebarIssue] = {}
    values = list(issue_ids)
    if not values:
        return out
    for start in range(0, len(values), SIDEBAR_BATCH_SIZE):
        chunk = values[start : start + SIDEBAR_BATCH_SIZE]
        try:
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT id, number, title FROM issues WHERE id IN :ids"
                        ).bindparams(bindparam("ids", expanding=True)),
                        {"ids": chunk},
                    )
                ).fetchall()
        except Exception as err:
            logger.warning("sidebar issue identity read failed: %s", err)
            return out
        for row in rows:
            mapping = row._mapping
            out[row_str(mapping, "id")] = SidebarIssue(
                number=row_int(mapping, "number"),
                title=row_str(mapping, "title"),
            )
    return out


class IssueSidebarMixin:
    """Issue sidebar identity helpers on ``IssuesRepo``."""

    engine: Any

    async def issue_sidebar_identities(
        self, issue_ids: Sequence[str]
    ) -> dict[str, SidebarIssue]:
        return await issue_sidebar_identities(self.engine, issue_ids)


__all__ = [
    "SIDEBAR_BATCH_SIZE",
    "IssueSidebarMixin",
    "SidebarIssue",
    "issue_sidebar_identities",
]