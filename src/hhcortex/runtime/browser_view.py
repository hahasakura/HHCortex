"""Task panel browser view: screencast mirror, input forwarding, CDP state."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

from hhcortex.domain.models import (
    BrowserInputEvent,
    BrowserRequest,
    BrowserSnapshot,
    BrowserState,
    BrowserTab,
)

from . import browser_agent, browser_file, browser_inspect
from .browser import BrowserEndpoint, lookup_browser_endpoint
from .browser_cdp import (
    CDPClient,
    CDPMessage,
    ctx_cancelled,
    new_cdp_client,
    wait_ctx,
    wait_timeout_ctx,
)
from .browser_devserver import handle_dev_server_http
from .browser_inspect import clamp_unit

BROWSER_VIEW_IDLE = 60.0
BROWSER_CONTENT_REFRESH = 1.0
BROWSER_MOTION_QUALITY = 60
BROWSER_MOTION_SETTLE = 0.4
BROWSER_SETTLED_FRAME_WAIT = 0.3

BROWSER_MOUSE_ACTIONS = {"down": "mousePressed", "up": "mouseReleased", "move": "mouseMoved"}

BROWSER_VIEW_READS = {"", "status", "frame"}


@dataclass
class BrowserTarget:
    id: str = ""
    title: str = ""
    url: str = ""
    created: float = 0.0

    def __post_init__(self) -> None:
        if hasattr(self.created, "timestamp"):
            self.created = float(self.created.timestamp())
        else:
            self.created = float(self.created or 0.0)


@dataclass
class CDPTargetInfo:
    target_id: str = ""
    type: str = ""
    title: str = ""
    url: str = ""
    attached: bool = False

    @classmethod
    def from_wire(cls, data: Any) -> CDPTargetInfo:
        if not isinstance(data, dict):
            raise TypeError("invalid target info")
        return cls(
            target_id=str(data.get("targetId") or ""),
            type=str(data.get("type") or ""),
            title=str(data.get("title") or ""),
            url=str(data.get("url") or ""),
            attached=bool(data.get("attached")),
        )


def _go_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _decode_params(params: Any) -> Any:
    if params is None:
        raise ValueError("missing params")
    if isinstance(params, (bytes, bytearray)):
        return json.loads(bytes(params).decode("utf-8"))
    if isinstance(params, str):
        return json.loads(params)
    return params


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


class BrowserView:
    """The task panel's attachment to one run browser."""

    def __init__(self, **kwargs: Any) -> None:
        self.run_id: str = kwargs.pop("run_id", "")
        self.endpoint: BrowserEndpoint = kwargs.pop("endpoint", BrowserEndpoint())
        self.client: CDPClient | None = kwargs.pop("client", None)
        self.targets: dict[str, BrowserTarget] = kwargs.pop("targets", {})
        if self.targets is None:
            self.targets = {}
        self.active: str = kwargs.pop("active", "")
        self.session: str = kwargs.pop("session", "")
        self.frame: str = kwargs.pop("frame", "")
        self.seq: int = int(kwargs.pop("seq", 0) or 0)
        self.width: float = float(kwargs.pop("width", 0) or 0)
        self.height: float = float(kwargs.pop("height", 0) or 0)
        self.scroll_x: float = float(kwargs.pop("scroll_x", 0) or 0)
        self.scroll_y: float = float(kwargs.pop("scroll_y", 0) or 0)
        self.content_width: float = float(kwargs.pop("content_width", 0) or 0)
        self.content_height: float = float(kwargs.pop("content_height", 0) or 0)
        self.content_at: float = float(kwargs.pop("content_at", 0.0) or 0.0)
        self.content_busy: bool = bool(kwargs.pop("content_busy", False))
        self.last_used: float = float(kwargs.pop("last_used", time.time()))
        changed = kwargs.pop("changed", None)
        self.changed: asyncio.Event = changed if changed is not None else asyncio.Event()
        self.follow: bool = bool(kwargs.pop("follow", False))
        self.frame_width: int = int(kwargs.pop("frame_width", 0) or 0)
        self.motion: bool = bool(kwargs.pop("motion", False))
        self.motion_gen: int = int(kwargs.pop("motion_gen", 0) or 0)
        self.settled_frame_sampled: Callable[[], None] | None = kwargs.pop(
            "settled_frame_sampled", None
        )
        self.history_key: str = kwargs.pop("history_key", "")
        self.can_go_back: bool = bool(kwargs.pop("can_go_back", False))
        self.can_go_forward: bool = bool(kwargs.pop("can_go_forward", False))
        self._tasks: set[asyncio.Task[Any]] = set()

    # -- lifecycle / helpers -------------------------------------------------

    def _spawn(self, coro: Any) -> asyncio.Task[Any] | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return None
        task = loop.create_task(coro)
        self._tasks.add(task)

        def _done(done_task: asyncio.Task[Any]) -> None:
            self._tasks.discard(done_task)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                done_task.exception()

        task.add_done_callback(_done)
        return task

    def touch(self) -> None:
        self.last_used = time.time()

    async def reap_when_idle(self) -> None:
        try:
            if self.client is None:
                return
            while True:
                try:
                    await asyncio.wait_for(self.client.done.wait(), timeout=10.0)
                    break
                except TimeoutError:
                    pass
                if time.time() - self.last_used > BROWSER_VIEW_IDLE:
                    await self.client.close()
                    break
        finally:
            if BROWSER_VIEWS.get(self.run_id) is self:
                BROWSER_VIEWS.pop(self.run_id, None)

    def notify(self) -> None:
        old = self.changed
        self.changed = asyncio.Event()
        if old is not None:
            old.set()

    # -- CDP events ----------------------------------------------------------

    def on_event(self, msg: CDPMessage) -> None:
        if msg.method in ("Target.targetCreated", "Target.targetInfoChanged"):
            try:
                ev = _decode_params(msg.params)
            except Exception:
                return
            if not isinstance(ev, dict):
                return
            raw_info = ev.get("targetInfo")
            if not isinstance(raw_info, dict):
                return
            try:
                info = CDPTargetInfo.from_wire(raw_info)
            except Exception:
                return
            if info.type != "page":
                return
            target = self.targets.get(info.target_id)
            created = target is None
            if created:
                target = BrowserTarget(id=info.target_id, created=time.time())
                self.targets[target.id] = target
            target.title, target.url = info.title, info.url
            follow = created and self.follow and msg.method == "Target.targetCreated"
            self.notify()
            if follow:
                # Follow tabs the agent opens so the panel shows what it works on.
                self._spawn(self._attach_with_timeout(target.id, 10.0))
            return
        if msg.method == "Target.targetDestroyed":
            try:
                ev = _decode_params(msg.params)
            except Exception:
                return
            if not isinstance(ev, dict):
                return
            target_id = str(ev.get("targetId") or "")
            self.targets.pop(target_id, None)
            was_active = self.active == target_id
            if was_active:
                self.active, self.session = "", ""
            self.notify()
            if was_active:
                self._spawn(self._attach_latest_with_timeout(10.0))
            return
        if msg.method == "Page.screencastFrame":
            try:
                ev = _decode_params(msg.params)
            except Exception:
                return
            if not isinstance(ev, dict):
                return
            data = str(ev.get("data") or "")
            frame_session_id = ev.get("sessionId") or 0
            metadata = ev.get("metadata")
            if not isinstance(metadata, dict):
                metadata = {}
            current = msg.session_id == self.session
            refresh = False
            if current:
                self.frame = data
                self.width = float(metadata.get("deviceWidth") or 0)
                self.height = float(metadata.get("deviceHeight") or 0)
                self.scroll_x = float(metadata.get("scrollOffsetX") or 0)
                self.scroll_y = float(metadata.get("scrollOffsetY") or 0)
                self.seq += 1
                self.notify()
                if not self.content_busy and time.time() - self.content_at > BROWSER_CONTENT_REFRESH:
                    self.content_busy, refresh = True, True
            if refresh:
                self._spawn(self.refresh_content_size(msg.session_id))
            self._spawn(self._screencast_frame_ack(msg.session_id, frame_session_id))
            return

    async def _attach_with_timeout(self, target_id: str, timeout: float) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.attach(None, target_id), timeout=timeout)

    async def _attach_latest_with_timeout(self, timeout: float) -> None:
        next_id = self.latest_target()
        if next_id != "":
            await self._attach_with_timeout(next_id, timeout)

    async def _screencast_frame_ack(self, session: str, frame_session_id: Any) -> None:
        assert self.client is not None
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                self.client.call(
                    None,
                    session,
                    "Page.screencastFrameAck",
                    {"sessionId": frame_session_id},
                    None,
                ),
                timeout=5.0,
            )

    async def refresh_content_size(self, session: str) -> None:
        assert self.client is not None
        metrics: Any = None
        err: Exception | None = None
        try:
            metrics, err = await asyncio.wait_for(
                self.client.call(None, session, "Page.getLayoutMetrics", None, None),
                timeout=5.0,
            )
        except TimeoutError:
            err = TimeoutError("context deadline exceeded")
        except Exception as exc:
            err = exc
        self.content_busy = False
        self.content_at = time.time()
        if err is None and session == self.session and isinstance(metrics, dict):
            content = metrics.get("cssContentSize")
            if isinstance(content, dict):
                self.content_width = float(content.get("width") or 0)
                self.content_height = float(content.get("height") or 0)

    # -- target selection and attach ----------------------------------------

    def latest_target(self) -> str:
        best = ""
        best_at = 0.0
        for target_id, target in self.targets.items():
            if (
                best == ""
                or target.created > best_at
                or (target.created == best_at and target_id > best)
            ):
                best, best_at = target_id, target.created
        return best

    def active_id(self) -> str:
        return self.active

    async def attach(self, ctx: Any, target_id: str) -> Exception | None:
        if target_id == "":
            return RuntimeError("标签页不存在")
        if self.active == target_id and self.session != "":
            return None
        assert self.client is not None
        previous = self.session
        attached, err = await self.client.call(
            ctx,
            "",
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
            None,
        )
        if err is not None:
            return err
        attached_session = ""
        if isinstance(attached, dict):
            attached_session = str(attached.get("sessionId") or "")
        if previous != "":
            await self.client.call(ctx, previous, "Page.stopScreencast", None, None)
            await self.client.call(
                ctx, "", "Target.detachFromTarget", {"sessionId": previous}, None
            )
        self.active, self.session = target_id, attached_session
        self.notify()
        session = attached_session
        await self.client.call(ctx, session, "Page.enable", None, None)
        metrics, metrics_err = await self.client.call(
            ctx, session, "Page.getLayoutMetrics", None, None
        )
        if metrics_err is None:
            shot, shot_err = await self.client.call(
                ctx,
                session,
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 70},
                None,
            )
            if (
                shot_err is None
                and isinstance(shot, dict)
                and str(shot.get("data") or "") != ""
                and self.session == session
            ):
                self.frame = str(shot.get("data") or "")
                viewport = metrics.get("cssVisualViewport") if isinstance(metrics, dict) else None
                if isinstance(viewport, dict):
                    self.width = float(viewport.get("clientWidth") or 0)
                    self.height = float(viewport.get("clientHeight") or 0)
                else:
                    self.width, self.height = 0.0, 0.0
                self.seq += 1
                self.notify()
        _, err = await self.client.call(
            ctx, session, "Page.startScreencast", self.screencast_params(), None
        )
        return err

    def screencast_params(self) -> dict[str, Any]:
        width = self.frame_width
        motion = self.motion
        if width <= 0 or width > 2560:
            width = 2560
        # Text needs a cleaner JPEG than photos; 80 keeps edges sharp at about
        # twice the bytes of 60.
        quality = 80
        if motion:
            width, quality = width // 2, BROWSER_MOTION_QUALITY
        width = max(width, 320)
        return {
            "format": "jpeg",
            "quality": quality,
            "maxWidth": width,
            "maxHeight": min(2 * width, 4000),
            "everyNthFrame": 1,
        }

    async def mark_motion(self, ctx: Any) -> None:
        self.motion_gen += 1
        gen = self.motion_gen
        start = not self.motion
        session = self.session
        self.motion = True
        if start and session != "":
            await self.restart_screencast(ctx, session)
        frame_wait = BROWSER_SETTLED_FRAME_WAIT
        settle_delay = BROWSER_MOTION_SETTLE
        self._spawn(self._settle_motion(gen, settle_delay, frame_wait))

    async def _settle_motion(self, gen: int, settle_delay: float, frame_wait: float) -> None:
        await asyncio.sleep(settle_delay)
        if gen != self.motion_gen or not self.motion:
            return
        self.motion = False
        session = self.session
        if session == "":
            return
        with contextlib.suppress(Exception):
            async with asyncio.timeout(5.0):
                await self.restart_screencast(None, session)
                await self.ensure_settled_frame(None, session, frame_wait)

    async def restart_screencast(self, ctx: Any, session: str) -> None:
        assert self.client is not None
        await self.client.call(ctx, session, "Page.stopScreencast", None, None)
        await self.client.call(
            ctx, session, "Page.startScreencast", self.screencast_params(), None
        )

    async def ensure_settled_frame(self, ctx: Any, session: str, wait: float) -> None:
        seq = self.seq
        sampled = self.settled_frame_sampled
        if sampled is not None:
            sampled()
        if not await wait_timeout_ctx(ctx, wait):
            return

        def stale() -> bool:
            return self.session == session and self.seq == seq and not self.motion

        if not stale():
            return
        assert self.client is not None
        shot, err = await self.client.call(
            ctx,
            session,
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": 80},
            None,
        )
        if err is not None or not isinstance(shot, dict) or str(shot.get("data") or "") == "":
            return
        if stale():
            self.frame = str(shot.get("data") or "")
            self.seq += 1
            self.notify()

    async def set_frame_width(self, ctx: Any, width: int) -> Exception | None:
        changed = self.frame_width != width
        self.frame_width = width
        session = self.session
        if not changed or session == "":
            return None
        assert self.client is not None
        await self.client.call(ctx, session, "Page.stopScreencast", None, None)
        _, err = await self.client.call(
            ctx, session, "Page.startScreencast", self.screencast_params(), None
        )
        return err

    async def cached_history_flags(self, ctx: Any, url: str) -> tuple[bool, bool]:
        key = self.active + "\x00" + url
        if key == self.history_key:
            return self.can_go_back, self.can_go_forward
        back, forward = await self.history_flags(ctx)
        self.history_key, self.can_go_back, self.can_go_forward = key, back, forward
        return back, forward

    async def wait_frame(self, ctx: Any, after: int, wait_ms: int) -> None:
        if wait_ms <= 0 or wait_ms > 4000:
            wait_ms = 4000
        deadline = time.monotonic() + wait_ms / 1000.0
        while True:
            if self.seq > after:
                return
            if ctx_cancelled(ctx):
                return
            if self.client is None or self.client.closed():
                return
            changed = self.changed
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            waiters: set[asyncio.Future[Any]] = {
                asyncio.ensure_future(changed.wait()),
                asyncio.ensure_future(self.client.done.wait()),
            }
            if ctx is not None:
                waiters.add(asyncio.ensure_future(wait_ctx(ctx)))
            try:
                done, _ = await asyncio.wait(
                    waiters, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for task in waiters:
                    if not task.done():
                        task.cancel()
                for task in waiters:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            if not done:
                return
            if self.client.done in waiters and self.client.closed():
                return
            if ctx is not None and ctx_cancelled(ctx):
                return

    def state(self, after: int) -> BrowserState:
        available = self.client is not None and not self.client.closed()
        state = BrowserState(
            available=available,
            kind=self.endpoint.kind,
            seq=self.seq,
            width=self.width,
            height=self.height,
            scroll_x=self.scroll_x,
            scroll_y=self.scroll_y,
            content_width=self.content_width,
            content_height=self.content_height,
        )
        if not state.available:
            state.reason = "浏览器连接已断开"
        if self.seq > after:
            state.frame = self.frame
        for target in self.targets.values():
            tab = BrowserTab(
                id=target.id,
                title=target.title,
                url=target.url,
                active=target.id == self.active,
            )
            state.tabs.append(tab)
            if tab.active:
                state.url, state.title = target.url, target.title
        sort_browser_tabs(state.tabs, self.targets)
        return state

    async def page_call(
        self, ctx: Any, method: str, params: Any = None
    ) -> tuple[Any, Exception | None]:
        session = self.session
        if session == "":
            return None, RuntimeError("没有可操作的标签页")
        assert self.client is not None
        return await self.client.call(ctx, session, method, params, None)

    def _client_call(
        self,
        ctx: Any,
        session: str,
        method: str,
        params: Any = None,
        timeout: float | None = None,
    ) -> Any:
        assert self.client is not None

        async def runner() -> tuple[Any, Exception | None]:
            try:
                if timeout is None:
                    return await self.client.call(ctx, session, method, params, None)
                return await asyncio.wait_for(
                    self.client.call(ctx, session, method, params, None),
                    timeout=timeout,
                )
            except TimeoutError:
                return None, RuntimeError("context deadline exceeded")

        return runner()

    async def navigate(self, ctx: Any, raw: str) -> Exception | None:
        target = (raw or "").strip()
        if target == "":
            return RuntimeError("请输入网址")
        if "://" not in target and not target.startswith("about:"):
            if " " in target or ("." not in target and not target.startswith("localhost")):
                target = "https://www.bing.com/search?q=" + quote_plus(target, safe="")
            elif target.startswith(("localhost", "127.0.0.1")):
                target = "http://" + target
            else:
                target = "https://" + target
        _, err = await self.page_call(ctx, "Page.navigate", {"url": target})
        return err

    async def navigation_history(
        self, ctx: Any, timeout: float | None = None
    ) -> tuple[dict[str, Any], Exception | None]:
        if self.session == "":
            return {}, RuntimeError("没有可操作的标签页")
        raw, err = await self._client_call(
            ctx, self.session, "Page.getNavigationHistory", None, timeout
        )
        if err is not None:
            return {}, err
        return (raw if isinstance(raw, dict) else {}), None

    async def history_flags(self, ctx: Any) -> tuple[bool, bool]:
        history, err = await self.navigation_history(ctx, timeout=2.0)
        if err is not None:
            return False, False
        current = int(history.get("currentIndex") or 0)
        entries = history.get("entries") or []
        return current > 0, current < len(entries) - 1

    async def history(self, ctx: Any, back: bool) -> Exception | None:
        history, err = await self.navigation_history(ctx)
        if err is not None:
            return err
        current = int(history.get("currentIndex") or 0)
        entries = history.get("entries") or []
        next_index = current - 1 if back else current + 1
        if next_index < 0 or next_index >= len(entries):
            return None
        entry = entries[next_index]
        entry_id = entry.get("id") if isinstance(entry, dict) else None
        _, err = await self.page_call(
            ctx, "Page.navigateToHistoryEntry", {"entryId": entry_id}
        )
        return err

    async def resize(self, ctx: Any, width: int, height: int) -> Exception | None:
        if width < 800 or height < 400 or width > 2560 or height > 2560:
            return RuntimeError("窗口尺寸超出范围")
        target = self.active_id()
        if target == "":
            return RuntimeError("没有可操作的标签页")
        assert self.client is not None
        window, err = await self.client.call(
            ctx, "", "Browser.getWindowForTarget", {"targetId": target}, None
        )
        if err is not None:
            return err
        window = window if isinstance(window, dict) else {}
        window_id = window.get("windowId") or 0
        bounds = window.get("bounds")
        bounds = bounds if isinstance(bounds, dict) else {}
        bounds_width = float(bounds.get("width") or 0)
        bounds_height = float(bounds.get("height") or 0)
        # Window bounds include (headless) browser chrome; size the viewport.
        chrome_w, chrome_h = 0.0, 0.0
        session = self.session
        if session != "":
            metrics, metrics_err = await self.client.call(
                ctx, session, "Page.getLayoutMetrics", None, None
            )
            viewport = (
                metrics.get("cssLayoutViewport") if isinstance(metrics, dict) else None
            )
            if metrics_err is None and isinstance(viewport, dict):
                client_height = float(viewport.get("clientHeight") or 0)
                if client_height > 0:
                    chrome_w = max(0.0, bounds_width - float(viewport.get("clientWidth") or 0))
                    chrome_h = max(0.0, bounds_height - client_height)
        _, err = await self.client.call(
            ctx,
            "",
            "Browser.setWindowBounds",
            {
                "windowId": window_id,
                "bounds": {
                    "width": width + int(chrome_w),
                    "height": height + int(chrome_h),
                    "windowState": "normal",
                },
            },
            None,
        )
        return err

    async def input(self, ctx: Any, events: list[BrowserInputEvent]) -> Exception | None:
        events = list(events or [])
        if len(events) > 200:
            events = events[:200]
        width, height = self.width, self.height
        if width <= 0 or height <= 0:
            width, height = 1280, 800
        for ev in events:
            ev_type = _field(ev, "type", "")
            ev_action = _field(ev, "action", "")
            ev_buttons = _field(ev, "buttons", 0)
            if ev_type == "wheel" or (
                ev_type == "mouse" and ev_action == "move" and ev_buttons != 0
            ):
                await self.mark_motion(ctx)
                break
        for ev in events:
            ev_type = _field(ev, "type", "")
            x = clamp_unit(float(_field(ev, "x", 0) or 0)) * width
            y = clamp_unit(float(_field(ev, "y", 0) or 0)) * height
            err: Exception | None = None
            if ev_type == "mouse":
                action = BROWSER_MOUSE_ACTIONS.get(_field(ev, "action", ""))
                if action is None or action == "":
                    continue
                button = _field(ev, "button", "") or "none"
                _, err = await self.page_call(
                    ctx,
                    "Input.dispatchMouseEvent",
                    {
                        "type": action,
                        "x": x,
                        "y": y,
                        "button": button,
                        "buttons": _field(ev, "buttons", 0),
                        "clickCount": _field(ev, "click_count", 0),
                        "modifiers": _field(ev, "modifiers", 0),
                    },
                )
            elif ev_type == "wheel":
                _, err = await self.page_call(
                    ctx,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseWheel",
                        "x": x,
                        "y": y,
                        "deltaX": _field(ev, "delta_x", 0),
                        "deltaY": _field(ev, "delta_y", 0),
                        "modifiers": _field(ev, "modifiers", 0),
                    },
                )
            elif ev_type == "key":
                params: dict[str, Any] = {
                    "key": _field(ev, "key", ""),
                    "code": _field(ev, "code", ""),
                    "windowsVirtualKeyCode": _field(ev, "key_code", 0),
                    "nativeVirtualKeyCode": _field(ev, "key_code", 0),
                    "modifiers": _field(ev, "modifiers", 0),
                }
                action = _field(ev, "action", "")
                if action == "down":
                    params["type"] = "rawKeyDown"
                    text = _field(ev, "text", "")
                    if text != "":
                        params["type"] = "keyDown"
                        params["text"] = text
                        params["unmodifiedText"] = text
                elif action == "up":
                    params["type"] = "keyUp"
                else:
                    continue
                _, err = await self.page_call(ctx, "Input.dispatchKeyEvent", params)
            elif ev_type == "text":
                text = _field(ev, "text", "")
                if text != "":
                    _, err = await self.page_call(ctx, "Input.insertText", {"text": text})
            if err is not None:
                return err
        return None

    # -- agent / inspect operations -----------------------------------------

    async def evaluate(
        self, ctx: Any, expression: str, out: Any = None
    ) -> tuple[Any, Exception | None]:
        return await browser_agent.evaluate(self, ctx, expression, out)

    async def snapshot(self, ctx: Any) -> tuple[BrowserSnapshot | None, Exception | None]:
        return await browser_agent.snapshot(self, ctx)

    async def settle(self, ctx: Any) -> None:
        await browser_agent.settle(self, ctx)

    async def click_ref(self, ctx: Any, ref: str) -> Exception | None:
        return await browser_agent.click_ref(self, ctx, ref)

    async def type_ref(
        self, ctx: Any, ref: str, text: str, submit: bool
    ) -> Exception | None:
        return await browser_agent.type_ref(self, ctx, ref, text, submit)

    async def press(self, ctx: Any, key: str) -> Exception | None:
        return await browser_agent.press(self, ctx, key)

    async def screenshot(self, ctx: Any) -> tuple[str, Exception | None]:
        return await browser_agent.screenshot(self, ctx)

    async def agent_operation(
        self, ctx: Any, req: BrowserRequest
    ) -> tuple[BrowserSnapshot | None, str, Exception | None]:
        return await browser_agent.agent_operation(self, ctx, req)

    async def inspect(
        self, ctx: Any, point: Any, detail: bool
    ) -> tuple[Any, Exception | None]:
        return await browser_inspect.inspect(self, ctx, point, detail)


BROWSER_VIEWS: dict[str, BrowserView] = {}


def sort_browser_tabs(
    tabs: list[BrowserTab], targets: dict[str, BrowserTarget]
) -> None:
    for i in range(1, len(tabs)):
        for j in range(i, 0, -1):
            a = targets.get(tabs[j - 1].id)
            b = targets.get(tabs[j].id)
            if a is None or b is None:
                break
            if a.created < b.created or (a.created == b.created and a.id <= b.id):
                break
            tabs[j - 1], tabs[j] = tabs[j], tabs[j - 1]


async def open_browser_view(
    ctx: Any, run_id: str
) -> tuple[BrowserView | None, Exception | None]:
    view = BROWSER_VIEWS.get(run_id)
    if view is not None and view.client is not None and not view.client.closed():
        return view, None
    endpoint, ok = await lookup_browser_endpoint(ctx, run_id)
    if not ok:
        return None, RuntimeError(
            "Agent 浏览器尚未启动：Agent 用到时会自动启动，也可以现在手动启动"
        )
    try:
        transport, err = await asyncio.wait_for(endpoint.dial(ctx), timeout=20.0)
    except TimeoutError:
        return None, RuntimeError("context deadline exceeded")
    if err is not None:
        return None, err
    view = BrowserView(
        run_id=run_id,
        endpoint=endpoint,
        targets={},
        changed=asyncio.Event(),
        last_used=time.time(),
    )
    view.client = new_cdp_client(transport, view.on_event)
    try:
        _, err = await asyncio.wait_for(
            view.client.call(
                ctx, "", "Target.setDiscoverTargets", {"discover": True}, None
            ),
            timeout=20.0,
        )
    except TimeoutError:
        err = RuntimeError("context deadline exceeded")
    if err is not None:
        await view.client.close()
        return None, err
    try:
        listed, listed_err = await asyncio.wait_for(
            view.client.call(ctx, "", "Target.getTargets", None, None), timeout=20.0
        )
    except TimeoutError:
        listed, listed_err = None, RuntimeError("context deadline exceeded")
    if listed_err is None and isinstance(listed, dict):
        infos = listed.get("targetInfos") or []
        if isinstance(infos, list):
            for raw_info in infos:
                if not isinstance(raw_info, dict):
                    continue
                try:
                    info = CDPTargetInfo.from_wire(raw_info)
                except Exception:
                    continue
                if info.type == "page":
                    view.targets[info.target_id] = BrowserTarget(
                        id=info.target_id, title=info.title, url=info.url
                    )
    target = view.latest_target()
    if target != "":
        await view.attach(ctx, target)
    else:
        created, created_err = await view.client.call(
            ctx, "", "Target.createTarget", {"url": "about:blank"}, None
        )
        if created_err is None and isinstance(created, dict):
            _, attach_err = await view.attach(
                ctx, str(created.get("targetId") or "")
            )
            del attach_err
    view.follow = True
    old = BROWSER_VIEWS.get(run_id)
    if old is not None and old is not view and old.client is not None:
        await old.client.close()
    BROWSER_VIEWS[run_id] = view
    view._spawn(view.reap_when_idle())
    return view, None


async def handle_browser(
    ctx: Any, run_id: str, req: BrowserRequest
) -> tuple[BrowserState, Exception | None]:
    operation = req.operation
    if operation == "http":
        # Dev server preview needs the sandbox network, not the CDP view.
        return await handle_dev_server_http(ctx, run_id, req.http)  # type: ignore[arg-type]
    if operation == "file":
        return await browser_file.handle_workspace_file(ctx, run_id, req.file)
    view, err = await open_browser_view(ctx, run_id)
    if err is not None or view is None:
        return (
            BrowserState(available=False, reason=str(err) if err is not None else ""),
            None,
        )
    view.touch()
    if operation in ("", "status", "start"):
        pass
    elif operation == "frame":
        await view.wait_frame(ctx, req.after, req.wait_ms)
    elif operation == "input":
        err = await view.input(ctx, req.events)
        if err is not None:
            return view.state(req.after), err
    elif operation == "navigate":
        err = await view.navigate(ctx, req.url)
        if err is not None:
            return view.state(req.after), err
    elif operation in ("back", "forward"):
        err = await view.history(ctx, operation == "back")
        if err is not None:
            return view.state(req.after), err
    elif operation == "reload":
        _, err = await view.page_call(ctx, "Page.reload", {})
        if err is not None:
            return view.state(req.after), err
    elif operation == "resize":
        if req.width > 0 or req.height > 0:
            err = await view.resize(ctx, req.width, req.height)
            if err is not None:
                return view.state(req.after), err
        if req.frame_width > 0:
            err = await view.set_frame_width(ctx, req.frame_width)
            if err is not None:
                return view.state(req.after), err
    elif operation == "activate":
        err = await view.attach(ctx, req.target_id)
        if err is not None:
            return view.state(req.after), err
    elif operation == "newTab":
        assert view.client is not None
        created, err = await view.client.call(
            ctx, "", "Target.createTarget", {"url": "about:blank"}, None
        )
        if err is not None:
            return view.state(req.after), err
        target_id = str(created.get("targetId") or "") if isinstance(created, dict) else ""
        err = await view.attach(ctx, target_id)
        if err is not None:
            return view.state(req.after), err
    elif operation == "closeTab":
        target = req.target_id or view.active_id()
        assert view.client is not None
        _, err = await view.client.call(
            ctx, "", "Target.closeTarget", {"targetId": target}, None
        )
        if err is not None:
            return view.state(req.after), err
    elif operation == "inspect":
        inspection, err = await view.inspect(ctx, req.point, req.detail)
        # Inspection never needs a frame: the panel already shows one.
        state = view.state(2**63 - 1)
        state.inspect = inspection
        return state, err
    elif operation in ("snapshot", "screenshot", "click", "type", "press"):
        snap, frame, err = await view.agent_operation(ctx, req)
        state = view.state(req.after)
        state.snapshot = snap
        if frame != "":
            state.frame = frame
        return state, err
    else:
        return (
            view.state(req.after),
            RuntimeError(f"不支持的浏览器操作 {_go_quote(operation)}"),
        )
    if operation not in BROWSER_VIEW_READS:
        view.history_key = ""
    state = view.state(req.after)
    if req.with_snapshot:
        await view.settle(ctx)
        snap, snap_err = await view.snapshot(ctx)
        state = view.state(req.after)
        state.snapshot = snap
        if snap_err is not None:
            return state, snap_err
    if operation in BROWSER_VIEW_READS:
        back, forward = await view.cached_history_flags(ctx, state.url)
        state.can_go_back, state.can_go_forward = back, forward
    return state, None


__all__ = [
    "BROWSER_CONTENT_REFRESH",
    "BROWSER_MOTION_QUALITY",
    "BROWSER_MOTION_SETTLE",
    "BROWSER_MOUSE_ACTIONS",
    "BROWSER_SETTLED_FRAME_WAIT",
    "BROWSER_VIEWS",
    "BROWSER_VIEW_IDLE",
    "BROWSER_VIEW_READS",
    "BrowserTarget",
    "BrowserView",
    "CDPTargetInfo",
    "clamp_unit",
    "handle_browser",
    "open_browser_view",
    "sort_browser_tabs",
]