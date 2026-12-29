"""Agent browser automation helpers: snapshot, click, type, press, screenshot."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any

from hhcortex.domain.models import BrowserRequest, BrowserSnapshot

from .browser_cdp import ctx_cancelled, wait_timeout_ctx

BROWSER_SNAPSHOT_ELEMENTS = 150
BROWSER_SNAPSHOT_TEXT = 12000
BROWSER_REF_ATTR = "data-agentflow-ref"

_SNAPSHOT_TEMPLATE = r"""(() => {
  const attr = "__REF_ATTR__", max = __MAX_ELEMENTS__, limit = __MAX_TEXT__;
  document.querySelectorAll("[" + attr + "]").forEach(e => e.removeAttribute(attr));
  const visible = e => { const r = e.getBoundingClientRect(); if (r.width < 1 || r.height < 1) return false; const s = getComputedStyle(e); return s.visibility !== "hidden" && s.display !== "none"; };
  const clean = v => String(v || "").replace(/\s+/g, " ").trim().slice(0, 80);
  const selector = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[role=radio],[role=option],[role=combobox],[role=textbox],[role=switch],[contenteditable=""],[contenteditable=true],[onclick]';
  const elements = [];
  let n = 0;
  for (const e of document.querySelectorAll(selector)) {
    if (elements.length >= max) break;
    if (!visible(e)) continue;
    const ref = "e" + (++n);
    e.setAttribute(attr, ref);
    const tag = e.tagName.toLowerCase(), type = (e.getAttribute("type") || "").toLowerCase();
    const role = e.getAttribute("role") || (tag === "a" ? "link" : tag === "input" ? (type || "text") : tag);
    const buttonValue = tag === "input" && ["button", "submit", "reset"].includes(type) ? e.value : "";
    const item = { ref, role, name: clean(e.getAttribute("aria-label") || e.innerText || buttonValue || e.getAttribute("placeholder") || e.title || e.getAttribute("alt") || e.getAttribute("name")) };
    if ((tag === "input" && !["button", "submit", "reset", "password", "checkbox", "radio"].includes(type)) || tag === "textarea" || tag === "select") item.value = clean(e.value);
    if (e.checked) item.checked = true;
    if (e.disabled) item.disabled = true;
    elements.push(item);
  }
  const text = String(document.body ? document.body.innerText : "").replace(/\n{3,}/g, "\n\n").trim();
  return { text: text.slice(0, limit), truncated: text.length > limit, elements };
})()"""

BROWSER_SNAPSHOT_SCRIPT = (
    _SNAPSHOT_TEMPLATE.replace("__REF_ATTR__", BROWSER_REF_ATTR)
    .replace("__MAX_ELEMENTS__", str(BROWSER_SNAPSHOT_ELEMENTS))
    .replace("__MAX_TEXT__", str(BROWSER_SNAPSHOT_TEXT))
)


@dataclass(frozen=True)
class BrowserKey:
    code: str
    key_code: int
    text: str


BROWSER_KEYS: dict[str, BrowserKey] = {
    "Enter": BrowserKey("Enter", 13, "\r"),
    "Tab": BrowserKey("Tab", 9, ""),
    "Escape": BrowserKey("Escape", 27, ""),
    "Backspace": BrowserKey("Backspace", 8, ""),
    "Delete": BrowserKey("Delete", 46, ""),
    "ArrowUp": BrowserKey("ArrowUp", 38, ""),
    "ArrowDown": BrowserKey("ArrowDown", 40, ""),
    "ArrowLeft": BrowserKey("ArrowLeft", 37, ""),
    "ArrowRight": BrowserKey("ArrowRight", 39, ""),
    "PageUp": BrowserKey("PageUp", 33, ""),
    "PageDown": BrowserKey("PageDown", 34, ""),
    "Home": BrowserKey("Home", 36, ""),
    "End": BrowserKey("End", 35, ""),
    " ": BrowserKey("Space", 32, " "),
}

_REF_INVALID = "ref 无效：请先获取页面快照，使用其中的元素 ref（如 e12）"
_ELEMENT_STALE = "找不到元素 %s：页面可能已变化，请重新获取快照"


def _go_quote(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def browser_ref_selector(ref: str) -> tuple[str | None, Exception | None]:
    ref = (ref or "").strip()
    if len(ref) < 2 or ref[0] != "e" or not _is_go_int(ref[1:]):
        return None, ValueError(_REF_INVALID)
    return f"document.querySelector('[{BROWSER_REF_ATTR}=\"{ref}\"]')", None


def _is_go_int(text: str) -> bool:
    if not text:
        return False
    body = text[1:] if text[0] in "+-" else text
    return bool(body) and body.isascii() and body.isdigit()


async def evaluate(view: Any, ctx: Any, expression: str, out: Any = None) -> tuple[Any, Exception | None]:
    session = view.session
    if not session:
        return None, RuntimeError("没有可操作的标签页")
    raw, err = await view.client.call(
        ctx,
        session,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": True},
        None,
    )
    if err is not None:
        return None, err
    result = raw if isinstance(raw, dict) else {}
    details = result.get("exceptionDetails")
    if details is not None:
        details = details if isinstance(details, dict) else {}
        exception = details.get("exception")
        msg = ""
        if isinstance(exception, dict):
            msg = str(exception.get("description") or "")
        if not msg:
            msg = str(details.get("text") or "")
        return None, RuntimeError(f"页面脚本执行失败：{msg}")
    inner = result.get("result")
    value = inner.get("value") if isinstance(inner, dict) else None
    if out is not None and value is not None:
        if isinstance(out, type) and hasattr(out, "from_wire"):
            try:
                return out.from_wire(value), None
            except Exception as exc:
                return None, exc
        if callable(out):
            return out(value), None
    return value, None


async def snapshot(view: Any, ctx: Any) -> tuple[BrowserSnapshot | None, Exception | None]:
    value, err = await evaluate(view, ctx, BROWSER_SNAPSHOT_SCRIPT)
    if err is not None:
        return None, err
    if value is None:
        return BrowserSnapshot(), None
    try:
        return BrowserSnapshot.from_wire(value), None
    except Exception as exc:
        return None, exc


async def settle(view: Any, ctx: Any) -> None:
    if not await wait_timeout_ctx(ctx, 0.4):
        return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not ctx_cancelled(ctx):
        try:
            ready, err = await asyncio.wait_for(evaluate(view, ctx, "document.readyState"), timeout=1.0)
        except TimeoutError:
            ready, err = None, TimeoutError("context deadline exceeded")
        if err is None and ready == "complete":
            return
        if not await wait_timeout_ctx(ctx, 0.2):
            return


def _decode_point(value: Any) -> tuple[float, float] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        return None
    lowered = {str(k).lower(): v for k, v in value.items()}
    return float(lowered.get("x") or 0.0), float(lowered.get("y") or 0.0)


async def click_ref(view: Any, ctx: Any, ref: str) -> Exception | None:
    selector, err = browser_ref_selector(ref)
    if err is not None:
        return err
    script = (
        "(() => { const e = " + str(selector) + "; if (!e) return null; "
        'e.scrollIntoView({block: "center", inline: "center"}); const r = e.getBoundingClientRect(); '
        "return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()"
    )
    value, err = await evaluate(view, ctx, script)
    if err is not None:
        return err
    point = _decode_point(value)
    if point is None:
        return RuntimeError(_ELEMENT_STALE % ref)
    x, y = point
    steps = [
        {"type": "mouseMoved", "x": x, "y": y},
        {"type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1},
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
    ]
    for step in steps:
        _, err = await view.page_call(ctx, "Input.dispatchMouseEvent", step)
        if err is not None:
            return err
    return None


async def type_ref(view: Any, ctx: Any, ref: str, text: str, submit: bool) -> Exception | None:
    err = await click_ref(view, ctx, ref)
    if err is not None:
        return err
    selector, _ = browser_ref_selector(ref)
    script = (
        "(() => { const e = " + str(selector) + "; if (!e) return false; e.focus(); "
        'if (typeof e.select === "function") e.select(); else { const r = document.createRange(); '
        "r.selectNodeContents(e); const s = getSelection(); s.removeAllRanges(); s.addRange(r); } return true; })()"
    )
    value, err = await evaluate(view, ctx, script)
    if err is not None:
        return err
    if not bool(value):
        return RuntimeError(_ELEMENT_STALE % ref)
    if text == "":
        err = await press(view, ctx, "Backspace")
        if err is not None:
            return err
    else:
        _, err = await view.page_call(ctx, "Input.insertText", {"text": text})
        if err is not None:
            return err
    if submit:
        return await press(view, ctx, "Enter")
    return None


async def press(view: Any, ctx: Any, key: str) -> Exception | None:
    if (key or "").lower() == "space":
        key = " "
    spec = BROWSER_KEYS.get(key)
    if spec is None:
        return RuntimeError(f"不支持的按键 {_go_quote(key)}")
    down: dict[str, Any] = {
        "type": "rawKeyDown",
        "key": key,
        "code": spec.code,
        "windowsVirtualKeyCode": spec.key_code,
        "nativeVirtualKeyCode": spec.key_code,
    }
    if spec.text != "":
        down["type"] = "keyDown"
        down["text"] = spec.text
        down["unmodifiedText"] = spec.text
    _, err = await view.page_call(ctx, "Input.dispatchKeyEvent", down)
    if err is not None:
        return err
    _, err = await view.page_call(
        ctx,
        "Input.dispatchKeyEvent",
        {
            "type": "keyUp",
            "key": key,
            "code": spec.code,
            "windowsVirtualKeyCode": spec.key_code,
            "nativeVirtualKeyCode": spec.key_code,
        },
    )
    return err


async def screenshot(view: Any, ctx: Any) -> tuple[str, Exception | None]:
    session = view.session
    if not session:
        return "", RuntimeError("没有可操作的标签页")
    params: dict[str, Any] = {"format": "jpeg", "quality": 75}
    metrics, metrics_err = await view.client.call(ctx, session, "Page.getLayoutMetrics", None, None)
    ratio = None
    ratio_err: Exception | None = None
    if metrics_err is None:
        ratio_raw, ratio_err = await view.client.call(
            ctx,
            session,
            "Runtime.evaluate",
            {"expression": "window.devicePixelRatio", "returnByValue": True},
            None,
        )
        if ratio_err is None and isinstance(ratio_raw, dict):
            inner = ratio_raw.get("result")
            if isinstance(inner, dict):
                ratio = inner.get("value")
    if metrics_err is None and ratio_err is None and isinstance(ratio, (int, float)) and ratio > 1:
        viewport = metrics.get("cssVisualViewport") if isinstance(metrics, dict) else None
        if isinstance(viewport, dict) and float(viewport.get("clientWidth") or 0) > 0:
            params["clip"] = {
                "x": float(viewport.get("pageX") or 0),
                "y": float(viewport.get("pageY") or 0),
                "width": float(viewport.get("clientWidth") or 0),
                "height": float(viewport.get("clientHeight") or 0),
                "scale": 1 / float(ratio),
            }
    shot, err = await view.client.call(ctx, session, "Page.captureScreenshot", params, None)
    if err is not None:
        return "", err
    data = shot.get("data") if isinstance(shot, dict) else ""
    return str(data or ""), None


async def agent_operation(
    view: Any, ctx: Any, req: BrowserRequest
) -> tuple[BrowserSnapshot | None, str, Exception | None]:
    operation = req.operation
    if operation == "screenshot":
        frame, err = await screenshot(view, ctx)
        return None, frame, err
    err: Exception | None = None
    if operation == "snapshot":
        pass
    elif operation == "click":
        err = await click_ref(view, ctx, req.ref)
    elif operation == "type":
        err = await type_ref(view, ctx, req.ref, req.text, req.submit)
    elif operation == "press":
        err = await press(view, ctx, req.key)
    if err is not None:
        return None, "", err
    if operation != "snapshot":
        await settle(view, ctx)
    snap, err = await snapshot(view, ctx)
    return snap, "", err


__all__ = [
    "BROWSER_KEYS",
    "BROWSER_REF_ATTR",
    "BROWSER_SNAPSHOT_ELEMENTS",
    "BROWSER_SNAPSHOT_SCRIPT",
    "BROWSER_SNAPSHOT_TEXT",
    "BrowserKey",
    "agent_operation",
    "browser_ref_selector",
    "click_ref",
    "evaluate",
    "press",
    "screenshot",
    "settle",
    "snapshot",
    "type_ref",
]