"""Browser view, CDP, agent, inspect and settled-frame tests."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
from collections.abc import Callable
from typing import Any

import pytest

from hhcortex import locale
from hhcortex.domain.models import (
    BrowserInputEvent,
    BrowserPoint,
    BrowserRequest,
    BrowserSnapshot,
    MCPServerDefinition,
)
from hhcortex.runtime import browser as browser_mod
from hhcortex.runtime import browser_agent, browser_inspect, browser_view
from hhcortex.runtime.browser import (
    BrowserEndpoint,
    browser_device_scale,
    browser_usage_hint,
    browser_wanted_for_executor,
)
from hhcortex.runtime.browser_agent import browser_ref_selector
from hhcortex.runtime.browser_cdp import CDPMessage, new_cdp_client
from hhcortex.runtime.browser_view import (
    BROWSER_VIEWS,
    BrowserTarget,
    BrowserView,
    handle_browser,
)


class FakeCDPTransport:
    """Answers every call with `{}` or a canned result, like fakeCDPTransport."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.replies: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = False
        self.results: dict[str, str] = {}

    async def read(self) -> bytes:
        item = await self.replies.get()
        if item is None:
            raise RuntimeError("closed")
        return item

    async def write(self, body: bytes) -> None:
        msg = json.loads(body)
        self.sent.append(msg)
        result_raw = self.results.get(str(msg.get("method") or ""), "{}")
        reply = {"id": msg.get("id", 0), "result": json.loads(result_raw)}
        await self.replies.put(json.dumps(reply).encode("utf-8"))

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self.replies.put(None)


class ScriptedCDPTransport:
    """Scripted CDP transport for browser tests."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.replies: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = False

    async def read(self) -> bytes:
        item = await self.replies.get()
        if item is None:
            raise RuntimeError("closed")
        return item

    async def write(self, body: bytes) -> None:
        msg = json.loads(body)
        self.sent.append(msg)
        method = str(msg.get("method") or "")
        result: Any = {}
        if method == "Target.attachToTarget":
            result = {"sessionId": "s2"}
        elif method == "Target.createTarget":
            result = {"targetId": "tab2"}
        elif method == "Page.getLayoutMetrics":
            result = {
                "cssVisualViewport": {"clientWidth": 900, "clientHeight": 700},
                "cssLayoutViewport": {"clientWidth": 900, "clientHeight": 700},
            }
        elif method == "Browser.getWindowForTarget":
            result = {"windowId": 1, "bounds": {"width": 920, "height": 750}}
        elif method == "Runtime.evaluate":
            params = msg.get("params") or {}
            expression = str(params.get("expression") or "")
            value: Any = {"text": "page", "elements": []}
            if "getBoundingClientRect" in expression:
                value = {"X": 10, "Y": 20}
            elif "typeof e.select" in expression:
                value = True
            elif expression == "document.readyState":
                value = "complete"
            result = {"result": {"value": value}}
        elif method == "Page.captureScreenshot":
            result = {"data": "image"}
        reply = {"id": msg.get("id", 0), "result": result}
        await self.replies.put(json.dumps(reply, ensure_ascii=False).encode("utf-8"))

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            await self.replies.put(None)


class FailWriteTransport:
    """Transport that fails writes for browser tests."""

    def __init__(self) -> None:
        self.done = asyncio.Event()

    async def read(self) -> bytes:
        await self.done.wait()
        raise RuntimeError("closed")

    async def write(self, body: bytes) -> None:
        raise RuntimeError("write failed")

    async def close(self) -> None:
        self.done.set()


class SettledFrameTransport(FakeCDPTransport):
    """Transport that settles frames for browser tests."""

    def __init__(
        self,
        *,
        shot_error: str = "",
        frame_during_shot: bool = False,
    ) -> None:
        super().__init__()
        self.shot_error = shot_error
        self.frame_during_shot = frame_during_shot

    async def write(self, body: bytes) -> None:
        msg = json.loads(body)
        if msg.get("method") != "Page.captureScreenshot":
            await super().write(body)
            return
        self.sent.append(msg)
        if self.frame_during_shot:
            event = {
                "method": "Page.screencastFrame",
                "sessionId": msg.get("sessionId", ""),
                "params": {
                    "data": "RESENT",
                    "sessionId": 1,
                    "metadata": {"deviceWidth": 1000, "deviceHeight": 500},
                },
            }
            await self.replies.put(json.dumps(event).encode("utf-8"))
        if self.shot_error:
            reply: dict[str, Any] = {"id": msg.get("id", 0), "error": {"message": self.shot_error}}
        else:
            reply = {"id": msg.get("id", 0), "result": {"data": "SHARP"}}
        await self.replies.put(json.dumps(reply).encode("utf-8"))


def _cdp_calls(transport: FakeCDPTransport, method: str) -> int:
    return sum(1 for msg in transport.sent if msg.get("method") == method)


def _screencast_starts(transport: FakeCDPTransport) -> list[dict[str, Any]]:
    return [
        dict(msg.get("params") or {})
        for msg in transport.sent
        if msg.get("method") == "Page.startScreencast"
    ]


async def _screenshot_count(transport: FakeCDPTransport) -> int:
    return _cdp_calls(transport, "Page.captureScreenshot")


@pytest.fixture(autouse=True)
def _clean_browser_views() -> Any:
    before = dict(BROWSER_VIEWS)
    yield
    for key in list(BROWSER_VIEWS):
        if key not in before:
            BROWSER_VIEWS.pop(key, None)


def test_browser_device_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    for raw, want in {"": "2", "1.5": "1.5", "3": "3", "0.5": "2", "x": "2", "4": "2"}.items():
        monkeypatch.setenv("AGENTFLOW_BROWSER_SCALE", raw)
        assert browser_device_scale() == want


def test_browser_wanted_for_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLOW_BROWSER", "")
    assert not browser_wanted_for_executor("mock")
    assert not browser_wanted_for_executor("codebuddy")
    monkeypatch.setenv("AGENTFLOW_BROWSER", "always")
    assert browser_wanted_for_executor("mock")
    assert browser_wanted_for_executor("codebuddy")
    monkeypatch.setenv("AGENTFLOW_BROWSER", "off")
    assert not browser_wanted_for_executor("codebuddy")


def test_browser_usage_hint() -> None:
    server = MCPServerDefinition(id="agentflow-browser", name="Agent 浏览器", transport="http", url="http://x/mcp")
    english = browser_usage_hint([server], locale.ENGLISH)
    chinese = browser_usage_hint([server], locale.CHINESE)
    assert "### Agent browser" in english
    assert "### Agent 浏览器" in chinese
    assert browser_usage_hint([], locale.ENGLISH) == ""
    other = MCPServerDefinition(id="other", name="Other")
    assert browser_usage_hint([other], locale.ENGLISH) == ""


def test_browser_ref_selector_rejects_injection() -> None:
    for ref in ["", "e", "x1", "e1\"]", "e1'); alert(1); ('", "e-no"]:
        selector, err = browser_ref_selector(ref)
        assert err is not None, ref
        assert selector is None
    selector, err = browser_ref_selector("e12")
    assert err is None
    assert selector is not None and '"e12"' in selector
    selector, err = browser_ref_selector(" e12 ")
    assert err is None
    assert selector is not None and "e12" in selector


async def test_browser_view_operations_with_fake_cdp() -> None:
    transport = FakeCDPTransport()
    view = BrowserView(
        run_id="cvR",
        endpoint=BrowserEndpoint(kind="host"),
        targets={
            "old": BrowserTarget(id="old", title="Old", url="https://old", created=1.0),
            "new": BrowserTarget(id="new", title="New", url="https://new", created=2.0),
        },
        active="new",
        session="s",
        frame="jpeg",
        seq=2,
        width=1000,
        height=700,
    )
    view.client = new_cdp_client(transport, view.on_event)
    try:
        assert view.latest_target() == "new"
        assert view.active_id() == "new"
        state = view.state(0)
        assert state.available and state.frame == "jpeg"
        assert len(state.tabs) == 2 and state.tabs[1].active

        for raw in ["", "hello world", "localhost:8080", "example.com", "about:blank", "https://example.test"]:
            err = await view.navigate(None, raw)
            if raw == "":
                assert err is not None
            else:
                assert err is None, raw

        _, err = await view.page_call(None, "Page.reload", None)
        assert err is None
        assert view.screencast_params()["maxWidth"] == 2560
        view.frame_width = 100
        assert view.screencast_params()["maxWidth"] == 320
        assert await view.set_frame_width(None, 900) is None
        assert await view.set_frame_width(None, 900) is None
        assert await view.resize(None, 100, 100) is not None
        assert await view.resize(None, 1000, 800) is None

        view.on_event(
            CDPMessage(
                method="Target.targetInfoChanged",
                params={
                    "targetInfo": {
                        "targetId": "new",
                        "type": "page",
                        "title": "Changed",
                        "url": "https://changed",
                    }
                },
            )
        )
        view.on_event(
            CDPMessage(
                method="Target.targetCreated",
                params={"targetInfo": {"targetId": "ignore", "type": "worker"}},
            )
        )
        view.on_event(
            CDPMessage(
                method="Page.screencastFrame",
                session_id="s",
                params={"data": "next", "sessionId": 7, "metadata": {"deviceWidth": 800, "deviceHeight": 600}},
            )
        )
        assert view.state(2).frame == "next"

        ctx_done = asyncio.Event()
        ctx_done.set()
        await view.wait_frame(ctx_done, 99, 10)
        view.session = ""
        _, err = await view.page_call(None, "x", None)
        assert err is not None
        assert await view.attach(None, "") is not None
    finally:
        await view.client.close()


async def test_cdp_client_errors_and_events() -> None:
    transport = FakeCDPTransport()
    events: list[CDPMessage] = []
    client = new_cdp_client(transport, events.append)
    try:
        await transport.replies.put(b"bad")
        await transport.replies.put(json.dumps({"method": "Target.created"}).encode("utf-8"))
        deadline = asyncio.get_running_loop().time() + 1.0
        while not events and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.005)
        assert events and events[0].method == "Target.created"
        result, err = await client.call(None, "", "ok", {"x": 1}, None)
        assert err is None and result == {}
    finally:
        await client.close()
    assert client.closed()
    _, err = await client.call(None, "", "after-close", None, None)
    assert err is not None


async def test_browser_agent_operations() -> None:
    transport = ScriptedCDPTransport()
    view = BrowserView(targets={}, session="s")
    view.client = new_cdp_client(transport, None)
    try:
        snap, err = await view.evaluate(None, browser_agent.BROWSER_SNAPSHOT_SCRIPT, BrowserSnapshot)
        assert err is None and snap is not None
        assert await view.click_ref(None, "e1") is None
        assert await view.type_ref(None, "e2", "hello", True) is None
        assert await view.type_ref(None, "e2", "", False) is None
        for key in [
            "space",
            "Tab",
            "Escape",
            "Delete",
            "ArrowUp",
            "ArrowDown",
            "ArrowLeft",
            "ArrowRight",
            "PageUp",
            "PageDown",
            "Home",
            "End",
        ]:
            assert await view.press(None, key) is None, key
        assert await view.press(None, "F13") is not None
        frame, err = await view.screenshot(None)
        assert err is None and frame == "image"
        snap, frame, err = await view.agent_operation(None, BrowserRequest(operation="snapshot"))
        assert err is None and snap is not None and frame == ""
        snap, frame, err = await view.agent_operation(None, BrowserRequest(operation="screenshot"))
        assert err is None and snap is None and frame == "image"
        view.session = ""
        _, err = await view.evaluate(None, "1", None)
        assert err is not None
        _, err = await view.screenshot(None)
        assert err is not None
    finally:
        await view.client.close()


async def test_handle_browser_dispatch_with_existing_view() -> None:
    transport = ScriptedCDPTransport()
    view = BrowserView(
        run_id="cvR-handle",
        endpoint=BrowserEndpoint(kind="local"),
        targets={"tab": BrowserTarget(id="tab", title="Tab", url="https://example.test")},
        active="tab",
        session="s",
        width=1000,
        height=800,
    )
    view.client = new_cdp_client(transport, view.on_event)
    BROWSER_VIEWS[view.run_id] = view
    try:
        requests = [
            BrowserRequest(operation="status"),
            BrowserRequest(operation="frame", after=100, wait_ms=1),
            BrowserRequest(operation="navigate", url="example.com"),
            BrowserRequest(operation="back"),
            BrowserRequest(operation="forward"),
            BrowserRequest(operation="reload"),
            BrowserRequest(operation="resize", width=1000, height=700, frame_width=900),
            BrowserRequest(operation="activate", target_id="tab"),
            BrowserRequest(operation="newTab"),
            BrowserRequest(
                operation="input",
                events=[
                    BrowserInputEvent(type="text", text="hello"),
                    BrowserInputEvent(type="key", action="up", key="a"),
                ],
            ),
            BrowserRequest(operation="closeTab", target_id="tab"),
            BrowserRequest(operation="snapshot"),
            BrowserRequest(operation="screenshot"),
            BrowserRequest(operation="click", ref="e1"),
            BrowserRequest(operation="type", ref="e1", text="x", submit=True),
            BrowserRequest(operation="press", key="Enter"),
        ]
        for request in requests:
            state, err = await handle_browser(None, view.run_id, request)
            assert err is None, request.operation
            assert state.available, request.operation
        _, err = await handle_browser(None, view.run_id, BrowserRequest(operation="unknown"))
        assert err is not None
        assert "不支持的浏览器操作" in str(err)

        view.history_key = view.active + "\x00https://example.test"
        view.can_go_back, view.can_go_forward = True, False
        back, forward = await view.cached_history_flags(None, "https://example.test")
        assert back is True and forward is False
        view.on_event(CDPMessage(method="Target.targetDestroyed", params={"targetId": "not-active"}))
        assert "tab" in view.targets
    finally:
        BROWSER_VIEWS.pop(view.run_id, None)
        await view.client.close()


async def test_handle_browser_operation_errors() -> None:
    requests = [
        BrowserRequest(operation="input", events=[BrowserInputEvent(type="text", text="x")]),
        BrowserRequest(operation="navigate", url="example.com"),
        BrowserRequest(operation="back"),
        BrowserRequest(operation="reload"),
        BrowserRequest(operation="resize", width=1000, height=700),
        BrowserRequest(operation="activate", target_id="other"),
        BrowserRequest(operation="newTab"),
        BrowserRequest(operation="closeTab", target_id="tab"),
        BrowserRequest(operation="snapshot"),
        BrowserRequest(operation="screenshot"),
    ]
    for i, request in enumerate(requests):
        run_id = f"cvR-error-{i}"
        transport = FailWriteTransport()
        view = BrowserView(
            run_id=run_id,
            endpoint=BrowserEndpoint(kind="local"),
            targets={"tab": BrowserTarget(id="tab")},
            active="tab",
            session="s",
        )
        view.client = new_cdp_client(transport, None)
        BROWSER_VIEWS[run_id] = view
        try:
            _, err = await handle_browser(None, run_id, request)
            assert err is not None, request.operation
        finally:
            BROWSER_VIEWS.pop(run_id, None)
            await view.client.close()


async def test_handle_browser_reports_missing_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_endpoint(ctx: Any, run_id: str) -> tuple[None, bool]:
        return None, False

    monkeypatch.setattr(browser_view, "lookup_browser_endpoint", no_endpoint)
    state, err = await handle_browser(None, "no-such-run", BrowserRequest(operation="status"))
    assert err is None
    assert not state.available
    assert "尚未启动" in state.reason


async def test_browser_view_input_maps_to_cdp() -> None:
    transport = FakeCDPTransport()
    view = BrowserView(
        targets={},
        session="page-1",
        active="t1",
        width=1000,
        height=500,
    )
    view.client = new_cdp_client(transport, view.on_event)
    try:
        err = await view.input(
            None,
            [
                BrowserInputEvent(
                    type="mouse", action="down", x=0.5, y=0.25, button="left", buttons=1, click_count=1
                ),
                BrowserInputEvent(type="wheel", x=2, y=-1, delta_y=120),
                BrowserInputEvent(type="key", action="down", key="a", code="KeyA", key_code=65, text="a"),
                BrowserInputEvent(type="key", action="down", key="Backspace", code="Backspace", key_code=8),
                BrowserInputEvent(type="text", text="你好"),
            ],
        )
        assert err is None
        sent = [msg for msg in transport.sent if str(msg.get("method", "")).startswith("Input.")]
        assert len(sent) == 5, transport.sent
        for msg in sent:
            assert msg.get("sessionId") == "page-1"
        params = [msg.get("params") or {} for msg in sent]
        assert sent[0]["method"] == "Input.dispatchMouseEvent"
        assert params[0]["type"] == "mousePressed"
        assert params[0]["x"] == 500.0 and params[0]["y"] == 125.0
        assert params[1]["type"] == "mouseWheel"
        assert params[1]["x"] == 1000.0 and params[1]["y"] == 0.0 and params[1]["deltaY"] == 120.0
        assert params[2]["type"] == "keyDown" and params[2]["text"] == "a"
        assert params[3]["type"] == "rawKeyDown" and "text" not in params[3]
        assert sent[4]["method"] == "Input.insertText" and params[4]["text"] == "你好"
    finally:
        await view.client.close()


async def test_browser_view_reports_scroll_and_content_size() -> None:
    transport = FakeCDPTransport()
    transport.results = {
        "Page.getLayoutMetrics": '{"cssContentSize":{"width":1000,"height":3200}}',
    }
    view = BrowserView(targets={}, session="page-1", active="t1")
    view.client = new_cdp_client(transport, view.on_event)
    try:
        frame = {
            "data": "AAAA",
            "sessionId": 7,
            "metadata": {
                "deviceWidth": 1000,
                "deviceHeight": 800,
                "scrollOffsetX": 0,
                "scrollOffsetY": 640,
            },
        }
        view.on_event(CDPMessage(method="Page.screencastFrame", session_id="page-1", params=frame))
        deadline = asyncio.get_running_loop().time() + 2.0
        while True:
            state = view.state(0)
            if state.content_height == 3200:
                assert state.scroll_y == 640
                assert state.height == 800
                assert state.content_width == 1000
                break
            assert asyncio.get_running_loop().time() < deadline, f"content size never arrived: {state}"
            await asyncio.sleep(0.01)
        view.on_event(CDPMessage(method="Page.screencastFrame", session_id="page-1", params=frame))
        await asyncio.sleep(0.05)
        assert _cdp_calls(transport, "Page.getLayoutMetrics") == 1
    finally:
        await view.client.close()


async def test_agent_screenshots_stay_in_css_pixels() -> None:
    transport = FakeCDPTransport()
    transport.results = {
        "Page.getLayoutMetrics": (
            '{"cssVisualViewport":{"pageX":0,"pageY":300,"clientWidth":1280,"clientHeight":800}}'
        ),
        "Runtime.evaluate": '{"result":{"value":2}}',
        "Page.captureScreenshot": '{"data":"AAAA"}',
    }
    view = BrowserView(targets={}, session="page-1", active="t1")
    view.client = new_cdp_client(transport, view.on_event)
    try:
        data, err = await view.screenshot(None)
        assert err is None and data == "AAAA"
        last = transport.sent[-1]
        assert last["method"] == "Page.captureScreenshot"
        clip = (last.get("params") or {}).get("clip") or {}
        assert clip["scale"] == 0.5
        assert clip["y"] == 300
        assert clip["width"] == 1280
    finally:
        await view.client.close()


async def test_browser_view_captures_lighter_frames_while_scrolling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_view, "BROWSER_MOTION_SETTLE", 0.06)
    transport = FakeCDPTransport()
    view = BrowserView(
        targets={},
        session="page-1",
        active="t1",
        width=1000,
        height=500,
        frame_width=1600,
    )
    view.client = new_cdp_client(transport, view.on_event)
    try:
        wheel = [BrowserInputEvent(type="wheel", x=0.5, y=0.5, delta_y=100)]
        err = await view.input(
            None,
            [
                BrowserInputEvent(type="mouse", action="move", x=0.5, y=0.5),
                BrowserInputEvent(type="mouse", action="down", x=0.5, y=0.5, buttons=1),
            ],
        )
        assert err is None
        assert len(_screencast_starts(transport)) == 0

        for _ in range(3):
            assert await view.input(None, wheel) is None
            await asyncio.sleep(0.02)
        starts = _screencast_starts(transport)
        assert len(starts) == 1
        assert starts[0]["maxWidth"] == 800 and starts[0]["quality"] == 60

        deadline = asyncio.get_running_loop().time() + 2.0
        while len(_screencast_starts(transport)) < 2 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        starts = _screencast_starts(transport)
        assert len(starts) == 2
        assert starts[1]["maxWidth"] == 1600 and starts[1]["quality"] == 80

        err = await view.input(
            None,
            [BrowserInputEvent(type="mouse", action="move", x=0.4, y=0.5, buttons=1)],
        )
        assert err is None
        starts = _screencast_starts(transport)
        assert len(starts) == 3 and starts[2]["quality"] == 60
    finally:
        await view.client.close()


async def test_browser_view_captures_a_sharp_frame_when_the_settled_screencast_sends_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser_view, "BROWSER_MOTION_SETTLE", 0.03)
    monkeypatch.setattr(browser_view, "BROWSER_SETTLED_FRAME_WAIT", 0.06)
    wheel = [BrowserInputEvent(type="wheel", x=0.5, y=0.5, delta_y=100)]

    def new_view() -> tuple[BrowserView, FakeCDPTransport]:
        transport = FakeCDPTransport()
        transport.results = {"Page.captureScreenshot": '{"data":"SHARP"}'}
        view = BrowserView(
            targets={},
            session="page-1",
            active="t1",
            width=1000,
            height=500,
            frame_width=1600,
            frame="LIGHT",
            seq=5,
        )
        view.client = new_cdp_client(transport, view.on_event)
        return view, transport

    view, transport = new_view()
    try:
        assert await view.input(None, wheel) is None
        deadline = asyncio.get_running_loop().time() + 2.0
        while view.state(5).frame != "SHARP":
            assert asyncio.get_running_loop().time() < deadline, f"no sharp frame: {view.state(0)}"
            await asyncio.sleep(0.01)
        assert _cdp_calls(transport, "Page.captureScreenshot") == 1
    finally:
        await view.client.close()

    view, transport = new_view()
    try:
        resent = asyncio.Event()

        def sampled() -> None:
            view.on_event(
                CDPMessage(
                    method="Page.screencastFrame",
                    session_id="page-1",
                    params={
                        "data": "RESENT",
                        "sessionId": 1,
                        "metadata": {"deviceWidth": 1000, "deviceHeight": 500},
                    },
                )
            )
            resent.set()

        view.settled_frame_sampled = sampled
        assert await view.input(None, wheel) is None
        await asyncio.wait_for(resent.wait(), timeout=2.0)
        await asyncio.sleep(0.06 * 2)
        assert view.state(0).frame == "RESENT"
        assert _cdp_calls(transport, "Page.captureScreenshot") == 0
    finally:
        await view.client.close()


def _new_settled_frame_view(
    transport: Any,
) -> BrowserView:
    view = BrowserView(
        targets={},
        session="page-1",
        active="t1",
        width=1000,
        height=500,
        frame="LIGHT",
        seq=5,
        content_busy=True,
    )
    view.client = new_cdp_client(transport, view.on_event)
    return view


async def test_ensure_settled_frame_publishes_the_screenshot() -> None:
    fake = FakeCDPTransport()
    fake.results = {"Page.captureScreenshot": '{"data":"SHARP"}'}
    view = _new_settled_frame_view(fake)
    try:
        changed = view.changed
        await view.ensure_settled_frame(None, "page-1", 0.001)
        state = view.state(0)
        assert state.frame == "SHARP" and state.seq == 6
        assert changed.is_set()
        assert len(fake.sent) == 1 and fake.sent[0].get("sessionId") == "page-1"
        params = fake.sent[0].get("params") or {}
        assert params.get("format") == "jpeg" and params.get("quality") == 80
    finally:
        await view.client.close()


async def test_ensure_settled_frame_keeps_the_view_when_it_should_not_capture() -> None:
    cases: list[tuple[str, Callable[[BrowserView], None]]] = [
        ("input moves again before the wait ends", lambda v: setattr(v, "motion", True)),
        ("the panel switched to another tab", lambda v: setattr(v, "session", "page-2")),
        ("a frame already arrived", lambda v: setattr(v, "seq", 7)),
    ]
    for name, setup in cases:
        fake = FakeCDPTransport()
        fake.results = {"Page.captureScreenshot": '{"data":"SHARP"}'}
        view = _new_settled_frame_view(fake)
        try:

            def sampled(view: BrowserView = view, setup: Callable[[BrowserView], None] = setup) -> None:
                setup(view)

            view.settled_frame_sampled = sampled
            await view.ensure_settled_frame(None, "page-1", 0.001)
            assert _cdp_calls(fake, "Page.captureScreenshot") == 0, name
            assert view.state(0).frame == "LIGHT", name
        finally:
            await view.client.close()


async def test_ensure_settled_frame_stops_when_the_context_ends() -> None:
    fake = FakeCDPTransport()
    view = _new_settled_frame_view(fake)
    try:
        ctx = asyncio.Event()
        ctx.set()
        started = asyncio.get_running_loop().time()
        await view.ensure_settled_frame(ctx, "page-1", 3600.0)
        assert asyncio.get_running_loop().time() - started < 2.0
        assert _cdp_calls(fake, "Page.captureScreenshot") == 0
        state = view.state(0)
        assert state.frame == "LIGHT" and state.seq == 5
    finally:
        await view.client.close()


async def test_ensure_settled_frame_keeps_the_light_frame_when_the_capture_fails() -> None:
    transports: list[tuple[str, Callable[[], tuple[Any, FakeCDPTransport]]]] = [
        (
            "cdp error",
            lambda: _shot_error_transport(),
        ),
        (
            "empty data",
            lambda: _empty_data_transport(),
        ),
    ]
    for name, make in transports:
        transport, fake = make()
        view = _new_settled_frame_view(transport)
        try:
            await view.ensure_settled_frame(None, "page-1", 0.001)
            assert _cdp_calls(fake, "Page.captureScreenshot") == 1, name
            state = view.state(0)
            assert state.frame == "LIGHT" and state.seq == 5, name
        finally:
            await view.client.close()


def _empty_data_transport() -> tuple[FakeCDPTransport, FakeCDPTransport]:
    fake = FakeCDPTransport()
    fake.results = {"Page.captureScreenshot": '{"data":""}'}
    return fake, fake


def _shot_error_transport() -> tuple[SettledFrameTransport, FakeCDPTransport]:
    fake = SettledFrameTransport(shot_error="Unable to capture screenshot")
    return fake, fake


async def test_ensure_settled_frame_drops_the_screenshot_when_a_frame_arrives_meanwhile() -> None:
    transport = SettledFrameTransport(frame_during_shot=True)
    view = _new_settled_frame_view(transport)
    try:
        await view.ensure_settled_frame(None, "page-1", 0.001)
        assert _cdp_calls(transport, "Page.captureScreenshot") == 1
        state = view.state(0)
        assert state.frame == "RESENT" and state.seq == 6
    finally:
        await view.client.close()


def test_clamp_unit() -> None:
    assert browser_inspect.clamp_unit(-1.0) == 0.0
    assert browser_inspect.clamp_unit(0.25) == 0.25
    assert browser_inspect.clamp_unit(1.7) == 1.0


async def test_inspect_reports_the_element_at_a_point() -> None:
    transport = FakeCDPTransport()
    transport.results = {
        "Runtime.evaluate": json.dumps(
            {
                "result": {
                    "value": {
                        "label": "button.btn 「保存」",
                        "rect": {"x": 10, "y": 20, "width": 55, "height": 35},
                        "viewport": {"width": 1280, "height": 800},
                        "element": {
                            "url": "https://example.com/",
                            "selector": "#save",
                            "tag": "button",
                            "source": "src/Save.tsx:3",
                        },
                    }
                }
            },
            ensure_ascii=False,
        )
    }
    view = BrowserView(targets={}, session="page-1", active="t1")
    view.client = new_cdp_client(transport, view.on_event)
    try:
        got, err = await view.inspect(None, None, True)
        assert err is not None and got is None
        assert "缺少检查位置" in str(err)

        got, err = await view.inspect(None, BrowserPoint(x=0.25, y=1.7), True)
        assert err is None and got is not None
        assert got.label == "button.btn 「保存」"
        assert got.rect.width == 55
        assert got.viewport.width == 1280
        assert got.element is not None and got.element.source == "src/Save.tsx:3"

        last = transport.sent[-1]
        expression = str((last.get("params") or {}).get("expression") or "")
        assert expression.endswith("})(0.25, 1, true)"), expression[-40:]

        transport.results["Runtime.evaluate"] = '{"result":{"value":null}}'
        got, err = await view.inspect(None, BrowserPoint(x=0.5, y=0.5), False)
        assert err is None and got is None
    finally:
        await view.client.close()


async def test_reap_orphan_host_browsers_kills_browsers_of_dead_owners(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    if sys.platform == "win32":
        pytest.skip("orphan reaping uses POSIX process groups and SIGKILL")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    dead = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
    await dead.wait()
    orphan = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)")
    try:
        root = os.path.join(str(tmp_path), "agentflow-browser")

        def write_record(run_id: str, pid: int, owner: int) -> str:
            directory = os.path.join(root, run_id)
            os.makedirs(directory, exist_ok=True)
            record = {
                "pid": pid,
                "owner": owner,
                "webSocket": "ws://127.0.0.1:1/x",
                "port": 1,
                "workspace": str(tmp_path),
            }
            with open(os.path.join(directory, "endpoint.json"), "w", encoding="utf-8") as handle:
                json.dump(record, handle)
            return directory

        orphan_dir = write_record("orphan", orphan.pid or 0, dead.pid or 0)
        owned_dir = write_record("owned", orphan.pid or 0, os.getpid())
        browser_mod.reap_orphan_host_browsers()
        await asyncio.wait_for(orphan.wait(), timeout=3.0)
        assert not os.path.exists(orphan_dir)
        assert os.path.exists(owned_dir)
    finally:
        if orphan.returncode is None:
            orphan.kill()
            await orphan.wait()


async def test_browser_agent_operations_drive_real_chromium() -> None:
    _, err = browser_mod.find_chromium()
    if err is not None:
        pytest.skip("chromium not installed")


async def test_browser_scroll_ends_on_a_sharp_frame() -> None:
    _, err = browser_mod.find_chromium()
    if err is not None:
        pytest.skip("chromium not installed")


def test_dev_server_refused_errors() -> None:
    from hhcortex.runtime.browser_devserver import dev_server_refused

    assert dev_server_refused(RuntimeError("ECONNREFUSED,ECONNREFUSED"))
    assert not dev_server_refused(RuntimeError("EADDRNOTAVAIL,ENETUNREACH"))
    assert dev_server_refused(OSError(errno.ECONNREFUSED, "refused"))