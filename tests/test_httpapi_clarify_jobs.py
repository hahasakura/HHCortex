"""Tests for clarification jobs, hub, SSE streaming, parsing and HTTP handlers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import types
import urllib.parse
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import StreamingResponse

from hhcortex import locale
from hhcortex.domain import models
from hhcortex.httpapi import Server, create_app, new_server
from hhcortex.httpapi import clarify_jobs as cj
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.repo import open_test


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


@asynccontextmanager
async def _clarify_env() -> AsyncIterator[tuple[Any, Server, cj.ClarifyJobsHandler]]:
    async with _store() as store:
        server = new_server(store=store)
        handler = cj.ClarifyJobsHandler(server)
        try:
            yield store, server, handler
        finally:
            cj.set_clarify_exec_for_test(None)
            await _shutdown_handler(handler)


async def _shutdown_handler(handler: Any) -> None:
    hub = getattr(handler, "jobs", None)
    if not isinstance(hub, cj.ClarifyHub):
        return
    for job in list(hub.jobs.values()):
        job.cancel()
        handle = getattr(job, "removal_handle", None)
        if handle is not None:
            handle.cancel()
        task = job.task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
            except Exception:
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(Exception):
                        await task


class _Receive:
    """Deterministic ASGI receive used to simulate client disconnect."""

    def __init__(self, body: bytes = b"") -> None:
        self.body = body
        self.sent = False
        self.disconnected = False

    async def __call__(self) -> dict[str, Any]:
        if not self.sent:
            self.sent = True
            return {"type": "http.request", "body": self.body, "more_body": False}
        if self.disconnected:
            return {"type": "http.disconnect"}
        await asyncio.Event().wait()
        return {"type": "http.request", "body": b"", "more_body": False}


def _request(
    method: str = "POST",
    path: str = "/",
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
    path_params: dict[str, str] | None = None,
) -> tuple[Request, _Receive]:
    raw = b""
    if body is not None:
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
    merged: dict[str, str] = {}
    if body is not None:
        merged["content-type"] = "application/json"
    merged.update(headers or {})
    header_pairs = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in merged.items()]
    query_string = urllib.parse.urlencode(query or {}).encode("ascii") if query else b""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string,
        "root_path": "",
        "headers": header_pairs,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "path_params": dict(path_params or {}),
    }
    receiver = _Receive(raw)
    return Request(scope, receiver), receiver


async def _collect_stream(response: StreamingResponse, *, until: Any = None, timeout: float = 2.0) -> bytes:
    chunks: list[bytes] = []
    iterator = response.body_iterator
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(iterator.__anext__(), timeout=timeout)
            except StopAsyncIteration:
                break
            data = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
            chunks.append(data)
            joined = b"".join(chunks)
            if until is not None and until(joined):
                break
    finally:
        aclose = getattr(response.body_iterator, "aclose", None)
        if callable(aclose):
            await aclose()
    return b"".join(chunks)


async def _wait_until(predicate: Any, timeout: float = 2.0) -> Any:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        result = await predicate()
        if result:
            return result
        await asyncio.sleep(0.02)
    return await predicate()


def _json(resp: Any) -> Any:
    return json.loads(resp.body)


# --- HTTP and job lifecycle ---


async def test_issue_clarify_continues_after_client_disconnect() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    seen_langs: list[str] = []

    async def exec_fn(ctx: Any, issue: Any, request: Any, emit: Any) -> tuple[Any, str, dict[str, Any], None]:
        if emit is not None:
            emit("thought", {"kind": "thinking", "text": "still going"})
        seen_langs.append(locale.from_context())
        started.set()
        await release.wait()
        parsed = {
            "summary": "请补充验收标准",
            "questions": [
                {
                    "id": "q1",
                    "question": "怎么验收？",
                    "options": ["接口回归", "手工验收"],
                    "multiSelect": False,
                }
            ],
            "ready": False,
        }
        return parsed, json.dumps(parsed, ensure_ascii=False), {"analyzed": False}, None

    cj.set_clarify_exec_for_test(exec_fn)
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(
                id="iss-clarify-bg",
                project_id="platform",
                title="需要澄清",
                description="短",
                kind="requirement",
                status="backlog",
                clarification=models.ClarificationAssessment(status="needs_user"),
            )
        )
        req, receiver = _request(
            "POST",
            "/api/issues/iss-clarify-bg/chat-clarify",
            body={"message": "kickoff"},
            headers={"X-HHCortex-Language": "en"},
        )
        issue = await store.issues.issue("iss-clarify-bg")
        task = asyncio.create_task(handler.chat_clarify_issue(req, issue))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert seen_langs == ["en"]
        started_issue = await store.issues.issue("iss-clarify-bg")
        assert started_issue.clarification.started_at is not None
        assert started_issue.clarification.language == "en"
        receiver.disconnected = True
        resp = await asyncio.wait_for(task, timeout=2.0)
        assert resp.status_code == 200
        release.set()

        async def _persisted() -> Any:
            stored = await store.issues.issue("iss-clarify-bg")
            if stored.clarification.status == "in_progress" and len(stored.clarification.questions) > 0:
                return stored
            return None

        stored = await _wait_until(_persisted, timeout=2.0)
        assert stored is not None
        assert stored.clarification.started_at == started_issue.clarification.started_at


async def test_issue_clarify_sse_replay_after_attach() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_exec(ctx: Any, issue: Any, request: Any, emit: Any) -> tuple[Any, str, dict[str, Any], None]:
        emit("thought", {"kind": "thinking", "text": "replay-me"})
        started.set()
        await release.wait()
        parsed = {
            "summary": "还缺范围",
            "questions": [{"id": "q1", "question": "改哪个模块？", "options": ["A", "B"]}],
            "ready": False,
        }
        return parsed, json.dumps(parsed, ensure_ascii=False), {"analyzed": False}, None

    cj.set_clarify_exec_for_test(blocking_exec)
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(
                id="iss-clarify-sse",
                project_id="platform",
                title="SSE",
                kind="requirement",
                status="backlog",
            )
        )
        issue = await store.issues.issue("iss-clarify-sse")
        start_req, _ = _request(
            "POST", "/api/issues/iss-clarify-sse/chat-clarify", body={"message": "kickoff"}
        )
        start_task = asyncio.create_task(handler.chat_clarify_issue(start_req, issue))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        attach_req, _ = _request(
            "GET",
            "/api/issues/iss-clarify-sse/chat-clarify",
            headers={"Accept": "text/event-stream"},
        )
        response = await handler.attach_issue_clarify(attach_req, issue)
        assert isinstance(response, StreamingResponse)
        assert "text/event-stream" in response.headers["content-type"]
        data = await _collect_stream(response, until=lambda blob: b"replay-me" in blob)
        assert b"replay-me" in data
        release.set()
        await asyncio.wait_for(start_task, timeout=2.0)


async def test_issue_clarify_sanitizes_json_dump_options() -> None:
    dump = '{"type":"conversation_record","id":"tapd-chat","payload":{"comments":[{"body":"DescribeDomainLastPackageInfo"}]}}'

    def exec_fn(ctx: Any, issue: Any, request: Any, emit: Any) -> tuple[Any, str, dict[str, Any], None]:
        parsed = {
            "summary": "查不到套餐时接口返回了参数不合法",
            "questions": [
                {
                    "id": "q1",
                    "question": "查不到套餐时应该返回什么？",
                    "options": ["返回空数据", {"label": "保持参数不合法错误"}, dump],
                }
            ],
            "ready": False,
        }
        return parsed, json.dumps(parsed, ensure_ascii=False), {"analyzed": False}, None

    cj.set_clarify_exec_for_test(exec_fn)
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(
                id="iss-clarify-json-opt",
                project_id="platform",
                title="DescribeDomainLastPackageInfo 返回错误",
                kind="requirement",
                status="backlog",
            )
        )
        req, _ = _request(
            "POST",
            "/api/issues/iss-clarify-json-opt/chat-clarify",
            body={"message": "kickoff"},
        )
        issue = await store.issues.issue("iss-clarify-json-opt")
        resp = await handler.chat_clarify_issue(req, issue)
        assert resp.status_code == 200
        payload = _json(resp)
        parsed_questions = payload["parsed"]["questions"]
        assert len(parsed_questions) == 1
        assert parsed_questions[0]["options"] == ["返回空数据", "保持参数不合法错误"]
        stored = await store.issues.issue("iss-clarify-json-opt")
        _assert_clarify_options_clean(stored.clarification.questions)


def _assert_clarify_options_clean(questions: list[Any]) -> None:
    assert len(questions) == 1
    options = list(questions[0].options)
    assert options == ["返回空数据", "保持参数不合法错误"]
    for option in options:
        assert "conversation_record" not in option
        assert "{" not in option


async def test_persist_clarify_empty_questions_rejected() -> None:
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(
                id="iss-mcp-round",
                project_id="platform",
                title="MCP round",
                kind="requirement",
                source="tapd",
                external_ref=models.ExternalRef(source="tapd", external_id="202"),
            )
        )
        with pytest.raises(ValueError):
            await handler.persist_clarify_outcome(
                "iss-mcp-round",
                {
                    "summary": "正在读 TAPD 原单",
                    "questions": [],
                    "ready": False,
                    "mcpCalls": [{"tool": "stories_get"}],
                },
                "",
            )
        stored = await store.issues.issue("iss-mcp-round")
        assert stored.clarification.status != "ready"


async def test_persist_clarify_ready_promotes_backlog_to_todo() -> None:
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(
                id="iss-clarify-todo",
                project_id="platform",
                title="待澄清需求",
                kind="requirement",
                status="backlog",
            )
        )
        await store.issues.put_issue(
            models.Issue(
                id="iss-clarify-blocked",
                project_id="platform",
                title="失败重澄清",
                kind="requirement",
                status="blocked",
            )
        )
        stored = await handler.persist_clarify_outcome(
            "iss-clarify-todo",
            {"summary": "已确认返回空数据的语义", "questions": [], "ready": True},
            "",
        )
        assert stored.status == "todo"
        blocked = await handler.persist_clarify_outcome(
            "iss-clarify-blocked",
            {"summary": "失败后重新澄清", "questions": [], "ready": True},
            "",
        )
        assert blocked.status == "blocked"


async def test_persist_clarify_ready_waits_for_user_confirm() -> None:
    async with _clarify_env() as (store, _server, handler):
        handler.sync = object()
        await store.issues.put_issue(
            models.Issue(
                id="iss-ready-confirm",
                project_id="platform",
                title="ready",
                kind="requirement",
                source="tapd",
                description="原 TAPD 描述",
                external_ref=models.ExternalRef(source="tapd", external_id="202"),
            )
        )
        stored = await handler.persist_clarify_outcome(
            "iss-ready-confirm",
            {"summary": "查不到套餐时应返回空数据", "questions": [], "ready": True},
            "",
        )
        assert stored.clarification.status == "ready"
        assert stored.clarification.write_back_status == "pending"
        assert "原 TAPD 描述" in stored.description
        assert "## 慧核 澄清结论" in stored.description
        assert "查不到套餐时应返回空数据" in stored.description

        again = await handler.persist_clarify_outcome(
            "iss-ready-confirm",
            {"summary": "第二轮结论：返回空数据并记日志", "questions": [], "ready": True},
            "",
        )
        assert again.description.count("## 慧核 澄清结论") == 1
        assert "第二轮结论：返回空数据并记日志" in again.description
        assert "查不到套餐时应返回空数据" not in again.description


def test_clarify_stream_events_drops_protocol_json_thoughts() -> None:
    def line(kind: str, field: str, text: str) -> str:
        return json.dumps(
            {"type": "assistant", "message": {"content": [{"type": kind, field: text}]}},
            ensure_ascii=False,
        )

    for dump in (
        line("thinking", "thinking", '{"summary":"x","questions":[],"mcpCalls":[{"tool":"stories_get"}]}'),
        line("text", "text", '{"summary":"x","questions":[],"ready":false}'),
        line("thinking", "thinking", '```json\n{"mcpCalls":[]}\n```'),
        line("thinking", "thinking", '先读原单 {"summary":"x","questions":[],"mcpCalls":[]}'),
    ):
        assert cj.clarify_stream_events(dump) == []

    got = cj.clarify_stream_events(line("thinking", "thinking", "正在读 TAPD 原单"))
    assert len(got) == 1
    assert got[0]["text"] == "正在读 TAPD 原单"
    got = cj.clarify_stream_events(line("text", "text", "我先看 TAPD 原单和评论"))
    assert len(got) == 1
    assert got[0]["text"] == "我先看 TAPD 原单和评论"


async def test_persist_clarify_rejects_raw_dump() -> None:
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(id="iss-dump", project_id="platform", title="dump", kind="requirement")
        )
        with pytest.raises(ValueError):
            await handler.persist_clarify_outcome("iss-dump", None, '正在思考\n{"type":"conversation_record"}')
        stored = await store.issues.issue("iss-dump")
        assert stored.clarification.summary == ""


async def test_persist_clarify_keeps_session_id() -> None:
    async with _clarify_env() as (store, _server, handler):
        await store.issues.put_issue(
            models.Issue(
                id="iss-session",
                project_id="platform",
                title="session",
                kind="requirement",
                clarification=models.ClarificationAssessment(session_id="af-clarify-1", session_user_id=1),
            )
        )
        stored = await handler.persist_clarify_outcome(
            "iss-session",
            {
                "summary": "请补充验收标准",
                "questions": [
                    {"id": "q1", "question": "怎么验收？", "options": ["接口回归", "手工验收"]}
                ],
                "ready": False,
            },
            "",
        )
        assert stored.clarification.session_id == "af-clarify-1"
        assert stored.clarification.session_user_id == 1
        await handler.remember_clarify_session("iss-session", "new-session", 13)
        updated = await store.issues.issue("iss-session")
        assert updated.clarification.session_id == "new-session"
        assert updated.clarification.session_user_id == 13
        assert len(updated.clarification.history) == len(stored.clarification.history)
        assert updated.clarification.summary == stored.clarification.summary


async def test_composer_clarify_continues_after_client_disconnect() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def exec_fn(ctx: Any, issue: Any, request: Any, emit: Any) -> tuple[Any, str, dict[str, Any], None]:
        if emit is not None:
            emit("thought", {"kind": "thinking", "text": "composer still going"})
        started.set()
        await release.wait()
        parsed = {
            "summary": "请补充验收标准",
            "questions": [
                {
                    "id": "q1",
                    "question": "怎么验收？",
                    "options": ["接口回归", "手工验收"],
                    "multiSelect": False,
                }
            ],
            "ready": False,
        }
        raw = json.dumps(parsed, ensure_ascii=False)
        return parsed, raw, {"analyzed": False, "sessionId": "composer-sess"}, None

    cj.set_clarify_exec_for_test(exec_fn)
    async with _clarify_env() as (_store_obj, _server, handler):
        req, receiver = _request(
            "POST",
            "/api/chat-clarify",
            body={"projectId": "platform", "message": "加个徽章", "jobId": "composer-test-1"},
            headers={"Accept": "text/event-stream"},
        )
        response = await handler.chat_clarify(req)
        assert isinstance(response, StreamingResponse)
        await asyncio.wait_for(started.wait(), timeout=2.0)
        receiver.disconnected = True
        await asyncio.wait_for(
            _collect_stream(response, until=lambda blob: False),
            timeout=2.0,
        )
        release.set()
        job = handler.jobs.jobs["composer:composer-test-1"]
        await asyncio.wait_for(job.done.wait(), timeout=2.0)
        attach_req, _ = _request(
            "GET",
            "/api/chat-clarify",
            query={"jobId": "composer-test-1"},
            headers={"Accept": "text/event-stream"},
        )
        attach = await handler.attach_chat_clarify(attach_req)
        assert isinstance(attach, StreamingResponse)
        blob = await _collect_stream(attach, timeout=2.0)
        text = blob.decode("utf-8")
        assert "请补充验收标准" in text
        assert '"jobId":"composer-test-1"' in text
        assert '"startedAt":"' in text


async def test_composer_clarify_sse_replay_after_attach() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    holder: list[Any] = []

    async def exec_fn(ctx: Any, issue: Any, request: Any, emit: Any) -> tuple[Any, str, dict[str, Any], None]:
        emit("thought", {"kind": "thinking", "text": "composer-replay-me"})
        parsed = {
            "summary": "还缺范围",
            "questions": [{"id": "q1", "question": "改哪个模块？", "options": ["A", "B"]}],
            "ready": False,
        }
        holder.append((parsed, json.dumps(parsed, ensure_ascii=False), {"analyzed": False}, None))
        started.set()
        await release.wait()
        return holder[-1]

    cj.set_clarify_exec_for_test(exec_fn)
    async with _clarify_env() as (_store_obj, _server, handler):
        req, _ = _request(
            "POST",
            "/api/chat-clarify",
            body={"projectId": "platform", "message": "加徽章", "jobId": "composer-sse-1"},
            headers={"Accept": "text/event-stream"},
        )
        response = await handler.chat_clarify(req)
        assert isinstance(response, StreamingResponse)
        await asyncio.wait_for(started.wait(), timeout=2.0)
        attach_req, _ = _request(
            "GET",
            "/api/chat-clarify",
            query={"jobId": "composer-sse-1"},
            headers={"Accept": "text/event-stream"},
        )
        attach = await handler.attach_chat_clarify(attach_req)
        assert isinstance(attach, StreamingResponse)
        blob = await _collect_stream(attach, until=lambda chunk: b"composer-replay-me" in chunk)
        assert b"composer-replay-me" in blob
        release.set()
        job = handler.jobs.jobs["composer:composer-sse-1"]
        await asyncio.wait_for(job.done.wait(), timeout=2.0)


# --- Parsing helpers ---


def test_extract_json_object_prefers_stream_result_over_tool_dump() -> None:
    dump = '{"type":"conversation_record","id":"x","payload":{"comments":[{"body":"getDomainLastPackageInfo"}]}}'
    clarify = (
        '{"summary":"查不到套餐时不应报参数不合法","questions":[{"id":"q1",'
        '"question":"查不到套餐时返回什么？","options":["返回空数据","保持参数不合法"]}],"ready":false}'
    )
    raw = (
        '{"type":"assistant","message":{"content":[{"type":"text","text":'
        + json.dumps(dump, ensure_ascii=False)
        + "}]}}\n"
        + '{"type":"user","message":{"content":[{"type":"tool_result","content":'
        + json.dumps(dump, ensure_ascii=False)
        + "}]}}\n"
        + '{"type":"result","subtype":"success","result":'
        + json.dumps(clarify, ensure_ascii=False)
        + ',"is_error":false}'
    )
    parsed, _ = cj.extract_clarify_result_json(raw)
    assert isinstance(parsed, dict)
    assert parsed["summary"] == "查不到套餐时不应报参数不合法"
    questions = parsed["questions"]
    assert isinstance(questions, list)
    assert len(questions) == 1


def test_extract_json_object_rejects_dump_result() -> None:
    dump = '正在读取 TAPD 评论\n{"type":"conversation_record","id":"x","payload":{"comments":[{"body":"blob"}]}}'
    raw = (
        '{"type":"assistant","message":{"content":[{"type":"text","text":'
        + json.dumps(dump, ensure_ascii=False)
        + "}]}}\n"
        + '{"type":"result","subtype":"success","result":'
        + json.dumps(dump, ensure_ascii=False)
        + ',"is_error":false}'
    )
    parsed, src = cj.extract_clarify_result_json(raw)
    assert parsed is None
    assert src == ""


def test_extract_json_object_unwraps_bare_result_envelope() -> None:
    raw = '{"type":"result","result":"{\\"summary\\":\\"enough\\",\\"questions\\":[],\\"ready\\":true}"}'
    parsed, _ = cj.extract_clarify_result_json(raw)
    assert isinstance(parsed, dict)
    assert parsed["summary"] == "enough"


def test_extract_clarify_result_json_from_assistant_when_result_is_chat() -> None:
    clarify = (
        '{"summary":"需要额外支持高级路由型 CLB","questions":[{"id":"q1",'
        '"question":"先改哪条接入链路？","options":["部署","托管"]}],"ready":false}'
    )
    raw = (
        '{"type":"assistant","message":{"content":[{"type":"text","text":'
        + json.dumps("好的，我继续确认范围。\n" + clarify, ensure_ascii=False)
        + "}]}}\n"
        + '{"type":"result","subtype":"success","result":"好的，我继续确认范围。","is_error":false}'
    )
    parsed, _ = cj.extract_clarify_result_json(raw)
    assert isinstance(parsed, dict)
    assert parsed["summary"] == "需要额外支持高级路由型 CLB"


def test_extract_clarify_result_json_prefers_protocol_over_dump_result() -> None:
    dump = '{"type":"conversation_record","id":"x","payload":{"comments":[{"body":"blob"}]}}'
    clarify = (
        '{"summary":"国际站取回对齐国内站","questions":[{"id":"q1",'
        '"question":"过户失败怎么办？","options":["阻断","告警"]}],"ready":false}'
    )
    raw = (
        '{"type":"assistant","message":{"content":[{"type":"text","text":'
        + json.dumps(clarify, ensure_ascii=False)
        + "}]}}\n"
        + '{"type":"result","subtype":"success","result":'
        + json.dumps(dump, ensure_ascii=False)
        + ',"is_error":false}'
    )
    parsed, _ = cj.extract_clarify_result_json(raw)
    assert isinstance(parsed, dict)
    assert parsed["summary"] == "国际站取回对齐国内站"


def test_clarify_model_user_facing_ok() -> None:
    with pytest.raises(ValueError):
        cj.parse_clarify_model(None, "").user_facing_ok()
    got = cj.parse_clarify_model(
        {
            "summary": "还缺验收",
            "questions": [{"question": "怎么验收？", "options": ["接口回归", "手工验收"]}],
            "ready": False,
        },
        "",
    )
    got.user_facing_ok()
    mcp = cj.parse_clarify_model(
        {
            "summary": "先读原单",
            "mcpCalls": [{"tool": "stories_get"}],
            "ready": False,
        },
        "",
    )
    with pytest.raises(ValueError):
        mcp.user_facing_ok()


def test_parse_clarify_model_drops_json_dump_options() -> None:
    dump = '{"type":"conversation_record","id":"tapd-chat","payload":{"comments":[{"body":"DescribeDomainLastPackageInfo"}]}}'
    parsed = {
        "summary": "接口查不到套餐时返回了参数不合法",
        "questions": [
            {
                "id": "q1",
                "question": "查不到套餐时应该返回什么？",
                "options": [
                    "返回空数据",
                    {"id": "keep", "label": "保持参数不合法错误"},
                    dump,
                    {"type": "conversation_record", "id": "blob", "payload": dump},
                ],
            }
        ],
        "ready": False,
    }
    got = cj.parse_clarify_model(parsed, "")
    assert len(got.questions) == 1
    options = list(got.questions[0].options)
    assert options == ["返回空数据", "保持参数不合法错误"]
    for option in options:
        assert "conversation_record" not in option
        assert "{" not in option


def test_parse_clarify_model_parses_stringified_option_array() -> None:
    parsed = {
        "summary": "还缺验收",
        "questions": [{"question": "怎么验收？", "options": '["接口回归","手工验收"]'}],
    }
    got = cj.parse_clarify_model(parsed, "")
    assert len(got.questions) == 1
    options = list(got.questions[0].options)
    assert options == ["接口回归", "手工验收"]


def test_parse_clarify_model_extracts_questions_from_mixed_dump() -> None:
    mixed = (
        "代码已核实：取回拦截共 4 处\n"
        '{"summary":"国际站取回对齐国内站","questions":[{"id":"q4","question":"过户失败怎么办？",'
        '"options":["阻断过户","记录告警"]}],"ready":false,"mcpCalls":[]}'
    )
    got = cj.parse_clarify_model({"summary": mixed, "questions": [], "ready": False}, mixed)
    assert got.summary == "国际站取回对齐国内站"
    assert len(got.questions) == 1
    assert got.questions[0].question == "过户失败怎么办？"
    assert len(got.questions[0].options) == 2


def test_recover_native_clarification_requires_answerable_questions() -> None:
    for raw in (
        '{"summary":"还需确认业务原因","questions":[],"ready":false,"assessment":{"missing":["业务原因未明确"]}}',
        '{"summary":"还需确认输入方式","questions":[{"id":"q1","question":"如何输入 ID？","options":[]}],"ready":false}',
        '{"summary":"还需确认输入方式","questions":[{"id":"q1","question":"如何输入 ID？","options":["文件"]}],"ready":false}',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"已阅读代码，需要确认具体业务目的及输入方式才能继续实施。"}]}}',
    ):
        _, _, ok = cj.recover_native_clarification(raw)
        assert not ok, raw
    raw = '{"summary":"需要文件路径","questions":[{"id":"q1","question":"ID 文件在哪里？","options":[],"freeText":true}],"ready":false}'
    parsed, _, ok = cj.recover_native_clarification(raw)
    assert ok
    got = cj.parse_clarify_model(parsed, "")
    assert len(got.questions) == 1
    assert got.questions[0].free_text


def test_clarify_option_label_keeps_full_text() -> None:
    long_text = "国际站校验与限额" * 30
    got = cj.clarify_option_label(long_text)
    assert got == long_text
    assert "…" not in got


def test_strip_git_cli_noise() -> None:
    raw = "clone clarify workspace: exit status 128: \x1b[31mAuthentication failed\x1b[0m for 'https://git.example.com/a/b.git'"
    got = cj.stripGitCLINoise(raw)
    assert "[31m" not in got
    assert "\x1b" not in got
    assert "Authentication failed" in got


# --- Hub lifecycle and HTTP branches ---


async def test_clarify_hub_lifecycle_and_persistence() -> None:
    async with _clarify_env() as (store, _server, handler):
        project_id = "platform"
        issue_id = "cva-clarify-i"
        await store.issues.put_issue(models.Issue(id=issue_id, project_id=project_id, title="Need"))
        assert handler.job_running("") is False
        assert handler.job_running("missing") is False
        history = cj.history_to_clarify([models.ClarificationMessage(role="user", content="x")])
        assert len(history) == 1
        assert history[0]["content"] == "x"
        key = cj.composer_job_key(" composer:a !b ")
        assert key == "composer:ab"
        assert cj.composer_public_job_id(key) == "ab"
        assert len(cj.composer_job_key("a" * 100)) == len(cj.COMPOSER_JOB_PREFIX) + 80

        def exec_fn(ctx: Any, issue: Any, request: Any, emit: Any) -> tuple[Any, str, dict[str, Any], None]:
            emit("thought", {"text": "thinking"})
            emit("open", {"path": "x"})
            parsed = {
                "summary": "",
                "ready": False,
                "questions": [{"id": "q1", "question": "Pick?", "options": ["A", "B"]}],
            }
            return (
                parsed,
                '{"summary":"","ready":false,"questions":[{"id":"q1","question":"Pick?","options":["A","B"]}]}',
                {"sessionId": "sid"},
                None,
            )

        handler.jobs.exec = exec_fn
        job = await handler.ensure_clarify_job(models.Issue(id=issue_id), cj.ChatClarifyRequest(message="start"))
        await asyncio.wait_for(job.done.wait(), timeout=10.0)
        assert job.finished()
        assert handler.job_running(issue_id) is False
        saved = await store.issues.issue(issue_id)
        assert saved.clarification.status == "in_progress"
        assert len(saved.clarification.questions) == 1

        manual = cj.ClarifyJob(issue_id="manual", cancel=lambda: None)
        for index in range(cj.CLARIFY_THOUGHT_CAP + 5):
            manual.publish("thought", index)
        queue, replay, _result, _err_msg, done = manual.subscribe()
        assert not done
        assert len(replay) == cj.CLARIFY_THOUGHT_CAP
        manual.publish("done", {"ok": True})
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert event.type == "done"
        manual.unsubscribe(queue)
        manual.fail(500, "boom")
        manual.done.set()
        assert manual.finished()

        await store.issues.put_issue(
            models.Issue(
                id="cva-revert",
                project_id=project_id,
                title="R",
                clarification=models.ClarificationAssessment(
                    status="analyzing", questions=[models.ClarificationQuestion(id="q")]
                ),
            )
        )
        await handler.revert_analyzing("cva-revert", Exception("failure"))
        reverted = await store.issues.issue("cva-revert")
        assert reverted.clarification.status == "in_progress"
        assert reverted.clarification.write_back_error == "failure"
        await store.issues.put_issue(
            models.Issue(
                id="cva-revert-empty",
                project_id=project_id,
                title="R",
                clarification=models.ClarificationAssessment(status="analyzing"),
            )
        )
        await handler.revert_analyzing("cva-revert-empty", cj.ClarifyCanceledError())
        reverted_empty = await store.issues.issue("cva-revert-empty")
        assert reverted_empty.clarification.status == "needs_user"
        assert reverted_empty.clarification.write_back_error == ""

        with pytest.raises(ValueError):
            await handler.persist_clarify_outcome("missing", None, "bad")
        ready_parsed = {"summary": "Complete", "ready": True, "questions": []}
        ready = await handler.persist_clarify_outcome(
            issue_id, ready_parsed, '{"summary":"Complete","ready":true,"questions":[]}'
        )
        assert ready.clarification.status == "ready"
        assert ready.clarification.write_back_status == "skipped"

        ctx = cj.ClarifyJobContext("zh", cj.CLARIFY_JOB_TIMEOUT_SECONDS)
        ctx.cancel()
        cancel_job = cj.ClarifyJob(issue_id=issue_id, cancel=lambda: None)
        await handler.run_clarify_job(ctx, cancel_job, issue_id, cj.ChatClarifyRequest())
        assert cancel_job.finished()


async def test_clarify_composer_and_http_branches() -> None:
    bare = cj.StreamClarifyJobsMixin()
    with pytest.raises(ValueError, match="clarify hub not ready"):
        await bare.ensure_composer_job(models.Issue(), cj.ChatClarifyRequest())

    async with _clarify_env() as (_store_obj, _server, handler):
        handler.jobs.exec = lambda ctx, issue, request, emit: (
            {"ready": True, "summary": "ok"},
            '{"ready":true,"summary":"ok"}',
            {"sessionId": "s"},
            None,
        )
        job = await handler.ensure_composer_job(models.Issue(title="draft"), cj.ChatClarifyRequest(job_id="cva-job"))
        await asyncio.wait_for(job.done.wait(), timeout=10.0)
        _queue, _replay, result, err_msg, done = job.subscribe()
        assert done
        assert err_msg == ""
        assert result is not None
        assert result["jobId"] == "cva-job"

        req, _ = _request("GET", "/attach")
        resp = await handler.attach_chat_clarify(req)
        assert resp.status_code == 400
        req, _ = _request("GET", "/attach", query={"jobId": "missing"})
        resp = await handler.attach_chat_clarify(req)
        assert resp.status_code == 404
        req, _ = _request("GET", "/attach", query={"jobId": "x"})
        resp = await bare.attach_chat_clarify(req)
        assert resp.status_code == 404

        failing = cj.StreamClarifyJobsMixin()
        failing.jobs = cj.ClarifyHub(failing)
        failing.jobs.exec = lambda ctx, issue, request, emit: (None, "", None, Exception("failed"))
        req, _ = _request("POST", "/composer", body={})
        resp = await failing.handle_composer_clarify(
            req, models.Issue(title="draft"), cj.ChatClarifyRequest(job_id="fail")
        )
        assert resp.status_code == 500


async def test_chat_clarify_http_routes_and_cancel() -> None:
    async with _clarify_env() as (store, server, handler):
        server.add_route("POST", "/api/chat-clarify", lambda request: handler.chat_clarify(request))
        server.add_route("GET", "/api/chat-clarify", lambda request: handler.attach_chat_clarify(request))
        server.add_route("POST", "/api/chat-clarify/cancel", lambda request: handler.chat_clarify_cancel(request))
        server.add_route("GET", "/api/issues/:id/chat-clarify", lambda request: handler.chat_clarify_issue(request))
        server.add_route("POST", "/api/issues/:id/chat-clarify", lambda request: handler.chat_clarify_issue(request))
        server.add_route(
            "POST",
            "/api/issues/:id/chat-clarify/cancel",
            lambda request: handler.cancel_chat_clarify_issue(request),
        )
        await store.issues.put_issue(
            models.Issue(id="iss-http-1", project_id="platform", title="HTTP", status="backlog")
        )
        app = create_app(server)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            missing_project = await client.post("/api/chat-clarify", json={})
            assert missing_project.status_code == 400
            assert missing_project.json() == {"error": "projectId is required"}

            unknown_project = await client.post("/api/chat-clarify", json={"projectId": "nope"})
            assert unknown_project.status_code == 400
            assert unknown_project.json() == {"error": "project not found"}

            missing_attach = await client.get("/api/chat-clarify")
            assert missing_attach.status_code == 400
            assert missing_attach.json() == {"error": "jobId is required"}

            unknown_attach = await client.get("/api/chat-clarify", params={"jobId": "missing"})
            assert unknown_attach.status_code == 404

            missing_issue = await client.get("/api/issues/missing/chat-clarify")
            assert missing_issue.status_code == 404

            cancel_missing = await client.post("/api/chat-clarify/cancel", json={"jobId": "missing"})
            assert cancel_missing.status_code == 200
            assert cancel_missing.json() == {"cancelled": False}

            cancel_issue = await client.post("/api/issues/iss-http-1/chat-clarify/cancel")
            assert cancel_issue.status_code == 200
            assert cancel_issue.json() == {"cancelled": False}

            cj.set_clarify_exec_for_test(None)
            composer = await client.post(
                "/api/chat-clarify",
                json={"projectId": "platform", "message": "加个徽章", "jobId": "composer-http-1"},
            )
            assert composer.status_code == 200
            body = composer.json()
            assert body["jobId"] == "composer-http-1"
            assert body["parsed"]["summary"] == "需要补充可验证的验收标准"
            assert body["repository"] == {"analyzed": False, "reason": "test"}
            assert isinstance(body["startedAt"], str)
            assert body["sessionId"] == ""

        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking_exec(ctx: Any, issue: Any, request: Any, emit: Any) -> Any:
            started.set()
            await release.wait()
            return {"ready": True, "summary": "late"}, "", None, None

        cj.set_clarify_exec_for_test(blocking_exec)
        job = await handler.ensure_composer_job(
            models.Issue(title="draft"), cj.ChatClarifyRequest(job_id="composer-cancel-1")
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            cancelled = await client.post("/api/chat-clarify/cancel", json={"jobId": "composer-cancel-1"})
            assert cancelled.status_code == 200
            assert cancelled.json() == {"cancelled": True}
        await asyncio.wait_for(job.done.wait(), timeout=2.0)
        assert job.err == "分析已取消"
        release.set()


async def test_chat_clarify_cancel_global_legacy_and_composer() -> None:
    async with _clarify_env() as (_store_obj, _server, handler):
        called = asyncio.Event()
        handler.clarify_cancels = {"legacy-1": called.set}
        started = asyncio.Event()

        async def blocking_exec(ctx: Any, issue: Any, request: Any, emit: Any) -> Any:
            started.set()
            await asyncio.Event().wait()
            return None, "", None, None

        cj.set_clarify_exec_for_test(blocking_exec)
        job = await handler.ensure_composer_job(models.Issue(title="draft"), cj.ChatClarifyRequest(job_id="global-1"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        req, _ = _request("POST", "/api/chat-clarify/cancel", body={})
        resp = await handler.chat_clarify_cancel(req)
        assert resp.status_code == 200
        assert _json(resp) == {"cancelled": True}
        assert called.is_set()
        await asyncio.wait_for(job.done.wait(), timeout=2.0)
        assert job.finished()


async def test_clarify_job_failure_messages() -> None:
    zh_ctx = cj.ClarifyJobContext("zh", cj.CLARIFY_JOB_TIMEOUT_SECONDS)
    zh_ctx.set_deadline_exceeded()
    status, msg = cj.clarify_job_failure(zh_ctx, cj.ClarifyDeadlineError())
    assert status == 504
    assert msg == "AI 分析超时（10 分钟），请重试或简化需求描述"

    en_ctx = cj.ClarifyJobContext("en", cj.CLARIFY_JOB_TIMEOUT_SECONDS)
    en_ctx.set_deadline_exceeded()
    status, msg = cj.clarify_job_failure(en_ctx, cj.ClarifyDeadlineError())
    assert status == 504
    assert msg == "Analysis timed out after 10 minutes. Try again or simplify the work item description."

    cancel_zh = cj.ClarifyJobContext("zh", cj.CLARIFY_JOB_TIMEOUT_SECONDS)
    cancel_zh.cancel()
    assert cj.clarify_job_failure(cancel_zh, cj.ClarifyCanceledError()) == (500, "澄清已取消")
    cancel_en = cj.ClarifyJobContext("en", cj.CLARIFY_JOB_TIMEOUT_SECONDS)
    cancel_en.cancel()
    assert cj.clarify_job_failure(cancel_en, cj.ClarifyCanceledError()) == (500, "Clarification was canceled.")

    ok_ctx = cj.ClarifyJobContext("zh", cj.CLARIFY_JOB_TIMEOUT_SECONDS)
    assert cj.clarify_job_failure(ok_ctx, Exception("boom")) == (500, "boom")


async def test_predecessor_active_and_follow_stream() -> None:
    async with _clarify_env() as (_store_obj, _server, handler):
        handler.predecessor = None
        assert handler.predecessor_active() is False
        handler.predecessor = types.SimpleNamespace(is_set=lambda: False)
        assert handler.predecessor_active() is True
        handler.predecessor = types.SimpleNamespace(is_set=lambda: True)
        assert handler.predecessor_active() is False
        req, _ = _request("GET", "/follow")
        response = await cj.follow_predecessor_clarify(handler, req, "missing")
        assert isinstance(response, StreamingResponse)
        blob = await _collect_stream(response, until=lambda chunk: "服务升级中".encode() in chunk)
        assert "服务升级中，澄清仍在继续…" in blob.decode("utf-8")


def test_apply_clarification_submission_branches() -> None:
    issue = models.Issue(
        id="iss-submit",
        project_id="platform",
        title="提交",
        status="backlog",
        description="原描述",
        clarification=models.ClarificationAssessment(language="zh", status="needs_user"),
    )
    with pytest.raises(gh.HTTPError) as excinfo:
        cj.apply_clarification_submission(issue, {"summary": "", "ready": True})
    assert excinfo.value.status == 400
    assert excinfo.value.message == "clarification summary is required"

    updated, err = cj.apply_clarification_submission(
        issue,
        {
            "summary": "还缺两个问题",
            "ready": False,
            "history": [{"role": "user", "content": "答"}],
            "questions": [{"id": "q1", "question": "Q?", "options": ["A", "B"]}],
        },
    )
    assert err is None
    assert updated.clarification.status == "in_progress"
    assert updated.clarification.summary == "还缺两个问题"
    assert len(updated.clarification.history) == 1
    assert updated.clarification.history[0].content == "答"
    assert len(updated.clarification.questions) == 1
    assert updated.description == "原描述"

    ready, err = cj.apply_clarification_submission(updated, {"summary": "最终结论", "ready": True})
    assert err is None
    assert ready.clarification.status == "ready"
    assert ready.status == "todo"
    assert "原描述" in ready.description
    assert "## 慧核 澄清结论" in ready.description
    assert "最终结论" in ready.description
    assert ready.clarification.write_back_status == "pending"
    assert ready.clarification.write_back_fingerprint == hashlib.sha256("最终结论".encode()).hexdigest()

    empty_retry = models.Issue(
        id="iss-retry",
        project_id="platform",
        title="重试",
        clarification=models.ClarificationAssessment(language="zh", summary=""),
    )
    with pytest.raises(gh.HTTPError) as excinfo:
        cj.apply_clarification_submission(empty_retry, {"summary": "", "ready": True, "retry": True})
    assert excinfo.value.status == 400
    assert excinfo.value.message == "clarification summary is required"


def test_clarification_helpers() -> None:
    backlog = models.Issue(id="a", status="backlog")
    cj.promote_clarified_issue_todo(backlog)
    assert backlog.status == "todo"
    blocked = models.Issue(id="b", status="blocked")
    cj.promote_clarified_issue_todo(blocked)
    assert blocked.status == "blocked"

    description = "原始描述"
    updated = cj.append_clarification_description("zh", description, "旧结论A")
    assert "原始描述" in updated
    assert "## 慧核 澄清结论" in updated
    again = cj.append_clarification_description("zh", updated, "新结论B")
    assert again.count("## 慧核 澄清结论") == 1
    assert "新结论B" in again
    assert "旧结论A" not in again

    tapd_issue = models.Issue(
        id="tapd-1",
        source="tapd",
        external_ref=models.ExternalRef(source="tapd", external_id="1"),
        clarification=models.ClarificationAssessment(language="zh"),
    )
    assert cj.issue_synced_from_tracker(tapd_issue) is True
    comment = cj.clarification_comment(tapd_issue, "结论")
    assert "TAPD 需求" in comment
    assert "tapd-1" in comment
    local_issue = models.Issue(id="local-1", clarification=models.ClarificationAssessment(language="en"))
    assert cj.issue_synced_from_tracker(local_issue) is False
    assert "work item" in cj.clarification_comment(local_issue, "done")