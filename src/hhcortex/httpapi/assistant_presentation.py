"""Assistant presentation page-count mismatch."""

from __future__ import annotations

import re
from typing import Any

_ASSISTANT_REQUESTED_PAGES = re.compile(r"([0-9]{1,2}|[一二两三四五六七八九十]{1,3})\s*页")
_ASSISTANT_SLIDES_FENCE = re.compile(r"```(?:slides|ppt)\b[^\n]*\n(.*?)```", re.DOTALL)
_ASSISTANT_SLIDE_BREAK = re.compile(r"(?m)^\s*---\s*$")


def assistant_presentation_page_mismatch(message: str, request: str) -> tuple[int, int]:
    """Return (wanted, got) when a slide deck's page count contradicts the request."""
    count = ""
    for match in _ASSISTANT_REQUESTED_PAGES.finditer(request or ""):
        prefix = request[: match.start()].strip()
        # Editing "第 2 页" is not a request to change the total to two pages.
        if prefix.endswith("第"):
            continue
        count = match.group(1)
    if count == "":
        return 0, 0
    try:
        want = int(count)
    except ValueError:
        want = 0
    if want == 0:
        digits = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
        current = 0
        for ch in count:
            if ch == "十":
                if current == 0:
                    current = 1
                want += current * 10
                current = 0
            else:
                current = digits.get(ch, 0)
        want += current
    if want < 1 or want > 50:
        return 0, 0
    got = 0
    for block in _ASSISTANT_SLIDES_FENCE.finditer(message or ""):
        got = 0
        for page in _ASSISTANT_SLIDE_BREAK.split(block.group(1)):
            if page.strip() != "":
                got += 1
        if got != want:
            return want, got
    return 0, 0


class AssistantPresentationMixin:
    """Presentation helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = ["AssistantPresentationMixin", "assistant_presentation_page_mismatch", "register_routes"]