"""Page-element reference framing."""

from __future__ import annotations

import json
import re
from typing import Any

PAGE_ELEMENT_REFERENCE = "element"
PAGE_ELEMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PAGE_ELEMENT_STYLE_LIMIT = 32


def _truncate_runes(value: str, limit: int) -> str:
    try:
        from hhcortex.domain._util import truncate_runes

        return truncate_runes(value, limit)
    except Exception:
        return value[:limit]


def _get(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        snake = name
        if snake in obj:
            return obj[snake]
        return default
    return getattr(obj, name, default)


def _marshal_go(value: Any) -> str:
    out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _make_element(source: Any) -> Any:
    try:
        from hhcortex.domain import models

        element_cls = models.AssistantPageElement
        if isinstance(source, element_cls):
            element = element_cls(
                url=_truncate_runes(str(source.url or "").strip(), 2000),
                title=_truncate_runes(str(source.title or ""), 200),
                selector=_truncate_runes(str(source.selector or ""), 1000),
                tag=_truncate_runes(str(source.tag or ""), 40),
                text=_truncate_runes(str(source.text or ""), 500),
                html=_truncate_runes(str(source.html or ""), 4000),
                rect=source.rect,
                viewport=source.viewport,
                component=_truncate_runes(str(source.component or ""), 200),
                framework=_truncate_runes(str(source.framework or ""), 40),
                source=_truncate_runes(str(source.source or ""), 500),
            )
            raw_styles = source.styles
        elif isinstance(source, dict):
            element = element_cls.from_wire(source)
            element.url = _truncate_runes(str(element.url or "").strip(), 2000)
            element.title = _truncate_runes(str(element.title or ""), 200)
            element.selector = _truncate_runes(str(element.selector or ""), 1000)
            element.tag = _truncate_runes(str(element.tag or ""), 40)
            element.text = _truncate_runes(str(element.text or ""), 500)
            element.html = _truncate_runes(str(element.html or ""), 4000)
            element.component = _truncate_runes(str(element.component or ""), 200)
            element.framework = _truncate_runes(str(element.framework or ""), 40)
            element.source = _truncate_runes(str(element.source or ""), 500)
            raw_styles = source.get("styles")
        else:
            return None
    except Exception:
        element_cls = None
        from types import SimpleNamespace

        raw_styles = _get(source, "styles", {}) or {}
        element = SimpleNamespace(
            url=_truncate_runes(str(_get(source, "url", "") or "").strip(), 2000),
            title=_truncate_runes(str(_get(source, "title", "") or ""), 200),
            selector=_truncate_runes(str(_get(source, "selector", "") or ""), 1000),
            tag=_truncate_runes(str(_get(source, "tag", "") or ""), 40),
            text=_truncate_runes(str(_get(source, "text", "") or ""), 500),
            html=_truncate_runes(str(_get(source, "html", "") or ""), 4000),
            rect=_get(source, "rect", None),
            viewport=_get(source, "viewport", None),
            styles={},
            component=_truncate_runes(str(_get(source, "component", "") or ""), 200),
            framework=_truncate_runes(str(_get(source, "framework", "") or ""), 40),
            source=_truncate_runes(str(_get(source, "source", "") or ""), 500),
        )
    if raw_styles:
        styles: dict[str, str] = {}
        for key in sorted(raw_styles.keys()):
            if len(styles) == PAGE_ELEMENT_STYLE_LIMIT:
                break
            styles[_truncate_runes(str(key), 60)] = _truncate_runes(str(raw_styles[key]), 200)
        element.styles = styles
    return element


def page_element_context(ref: Any) -> tuple[Any, str]:
    ref_id = _get(ref, "id", "")
    element_source = _get(ref, "element", None)
    if not PAGE_ELEMENT_ID_PATTERN.match(str(ref_id or "")) or element_source is None:
        raise ValueError("页面元素引用无效")
    element = _make_element(element_source)
    if element is None:
        raise ValueError("页面元素引用无效")
    name = str(_get(ref, "name", "") or "")
    name = _truncate_runes(name, 80).strip() or element.tag
    wire = element.to_wire() if hasattr(element, "to_wire") else dict(vars(element))
    try:
        from hhcortex.domain import models

        canonical = models.AssistantReference(
            type=PAGE_ELEMENT_REFERENCE,
            id=str(ref_id),
            name=name,
            element=element,
        )
    except Exception:
        from types import SimpleNamespace

        canonical = SimpleNamespace(type=PAGE_ELEMENT_REFERENCE, id=str(ref_id), name=name, element=element)
    text = (
        "用户在对话侧栏的原生预览里选中的页面元素「"
        + name
        + "」，说明这一轮要改的位置。"
        + "有 source/component 时先按它找代码；需要核对时用 workbench_browser 打开 url 并按 selector 查看。元素信息："
        + _marshal_go(wire)
    )
    return canonical, text


class AssistantPageElementMixin:
    """Page element helpers attached to AssistantHandlers."""


def register_routes(server: Any) -> None:
    """No HTTP routes are owned by this helper module."""
    return


__all__ = [
    "PAGE_ELEMENT_ID_PATTERN",
    "PAGE_ELEMENT_REFERENCE",
    "PAGE_ELEMENT_STYLE_LIMIT",
    "AssistantPageElementMixin",
    "page_element_context",
    "register_routes",
]