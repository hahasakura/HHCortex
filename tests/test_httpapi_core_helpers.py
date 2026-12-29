"""Foundation tests for response, decode, query and artifact helpers."""

from __future__ import annotations

import hashlib

import pytest
from starlette.requests import Request

from hhcortex import apperr
from hhcortex.httpapi import binary_artifact, inflight
from hhcortex.httpapi import gin_helpers as gh


def _request(
    body: bytes = b"",
    *,
    method: str = "POST",
    headers: list[tuple[str, str]] | None = None,
    query: bytes = b"",
    client: tuple[str, int] = ("127.0.0.1", 123),
) -> Request:
    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    raw_headers = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or [])]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": query,
        "headers": raw_headers,
        "client": client,
        "server": ("testserver", 80),
    }
    return Request(scope, receive)


def test_go_json_marshal_matches_go_escaping_and_compactness():
    payload = {"z": 1, "a": "中文 <tag> & \u2028", "flag": True, "none": None}
    raw = gh.go_json_marshal(payload)
    assert raw == '{"z":1,"a":"中文 \\u003ctag\\u003e \\u0026 \\u2028","flag":true,"none":null}'
    assert gh.json_response({"ok": True}).body == b'{"ok":true}'
    response = gh.json_response({"ok": True}, 201, {"x-test": "1"})
    assert response.status_code == 201
    assert response.headers["content-type"] == "application/json; charset=utf-8"
    assert response.headers["x-test"] == "1"


def test_not_found_and_text_helpers():
    response = gh.not_found_text()
    assert response.status_code == 404
    assert response.body == b"404 page not found\n"
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    empty = gh.empty_response(204)
    assert empty.status_code == 204
    assert empty.body == b""
    assert gh.go_html_escape("a&<>\"'") == "a&amp;&lt;&gt;&#34;&#39;"
    assert gh.go_quote('a"b\\c\n') == '"a\\"b\\\\c\\n"'


def test_clip_run_text_and_knowledge_reference_cut():
    assert gh.clip_run_text("abcdef", 3) == "abc\u2026"
    assert gh.clip_run_text("abc", 3) == "abc"
    assert gh.clip_run_text("abc", 0) == ""
    clipped = gh.clip_run_text("prefix [[knowledge:doc-123", 20)
    assert clipped == "prefix\u2026"
    assert gh.clip_run_text("prefix [[knowledge:doc]] suffix", 40) == "prefix [[knowledge:doc]] suffix"


def test_respond_shapes_and_status_mapping():
    assert gh.respond(None).status_code == 200
    assert gh.respond(None).body == b'{"ok":true}'

    http_error = gh.respond(gh.HTTPError(409, "名称重复"))
    assert http_error.status_code == 409
    assert http_error.body.decode("utf-8") == '{"error":"名称重复"}'

    wrapped = RuntimeError("outer")
    wrapped.__cause__ = gh.HTTPError(404, "不存在")
    assert gh.respond(wrapped).status_code == 404
    assert gh.respond(wrapped).body.decode("utf-8") == '{"error":"不存在"}'

    generic = gh.respond(ValueError("坏请求"))
    assert generic.status_code == 400
    assert generic.body.decode("utf-8") == '{"error":"坏请求"}'

    disabled = gh.respond(RuntimeError("run execution is disabled on this instance"))
    assert disabled.status_code == 403
    assert disabled.body.decode("utf-8") == '{"error":"run execution is disabled on this instance"}'

    assert gh.app_err_status(apperr.Kind.INVALID) == 400
    assert gh.app_err_status(apperr.Kind.NOT_FOUND) == 404
    assert gh.app_err_status(apperr.Kind.CONFLICT) == 409
    assert gh.app_err_status(apperr.Kind.FORBIDDEN) == 403
    assert gh.app_err_status(apperr.Kind.UNAVAILABLE) == 503
    assert gh.app_err_status(apperr.Kind.UPSTREAM) == 502
    assert gh.app_err_status(999) == 400

    app_error = gh.respond(apperr.AppError(apperr.Kind.CONFLICT, "冲突", {"z": 1, "a": 2}))
    assert app_error.status_code == 409
    assert app_error.body == b'{"a":2,"error":"\xe5\x86\xb2\xe7\xaa\x81","z":1}'


def test_parse_json_go_style_errors():
    with pytest.raises(gh.HTTPError) as exc:
        gh.parse_json(b"")
    assert exc.value.status == 400
    assert exc.value.message == "EOF"

    with pytest.raises(gh.HTTPError) as exc:
        gh.parse_json(b"{")
    assert exc.value.message == "unexpected EOF"

    with pytest.raises(gh.HTTPError) as exc:
        gh.parse_json(b'{"a":}')
    assert exc.value.message == "invalid character '}' looking for beginning of value"

    with pytest.raises(gh.HTTPError) as exc:
        gh.parse_json(b"\xff")
    assert exc.value.status == 400

    assert gh.parse_json(b'{"a":1} trailing') == {"a": 1}
    assert gh.parse_json(b'{"n": 1.5, "ok": true}') == {"n": 1.5, "ok": True}


async def test_decode_limit_and_optional_and_peek():
    request = _request(b'{"value":"hello"}')
    assert await gh.decode(request) == {"value": "hello"}

    class _DataclassTarget:
        @classmethod
        def from_wire(cls, data: object) -> str:
            if not isinstance(data, dict):
                raise TypeError("json: cannot unmarshal into Go value")
            return str(data.get("value", ""))

    request = _request(b'{"value":"hello"}')
    assert await gh.decode(request, _DataclassTarget) == "hello"
    request = _request(b"[]")
    with pytest.raises(gh.HTTPError) as exc:
        await gh.decode(request, _DataclassTarget)
    assert exc.value.status == 400

    request = _request(b"")
    assert await gh.decode_optional(request, None) is None
    request = _request(b"{")
    with pytest.raises(gh.HTTPError) as exc:
        await gh.decode_optional(request)
    assert exc.value.status == 400

    request = _request(b'{"x":1}')
    assert await gh.peek_json(request) == {"x": 1}
    assert request.scope["hhcortex_body"] == b'{"x":1}'

    too_large = _request(b'{"x":"' + b"a" * 200 + b'"}')
    with pytest.raises(gh.HTTPError) as exc:
        await gh.peek_json(too_large, limit=64)
    assert exc.value.status == 413
    assert exc.value.message == gh.BODY_TOO_LARGE_MESSAGE

    too_large_decode = _request(b'{"x":"' + b"a" * 200 + b'"}')
    with pytest.raises(gh.HTTPError) as exc:
        await gh.decode(too_large_decode, limit=64)
    assert exc.value.status == 400
    assert exc.value.message == gh.BODY_TOO_LARGE_MESSAGE


def test_query_header_and_loopback_helpers():
    request = _request(
        headers=[("X-Test", "value")],
        query=b"a=1&a=2&empty=",
    )
    assert gh.query(request, "a") == "1"
    assert gh.query(request, "missing", "fallback") == "fallback"
    assert gh.query(request, "empty") == ""
    assert gh.header(request, "x-test") == "value"
    assert gh.header(request, "missing", "d") == "d"

    assert gh.is_loopback_addr("127.0.0.1:1")
    assert gh.is_loopback_addr("::1")
    assert not gh.is_loopback_addr("8.8.8.8:1")
    assert not gh.is_loopback_addr("bad")
    assert not gh.is_loopback_addr("")
    assert gh.scope_client_addr({"client": ("127.0.0.1", 5000)}) == "127.0.0.1:5000"
    assert gh.scope_client_addr({"client": ("testclient", 50000)}) == "testclient:50000"
    assert gh.scope_client_addr({}) == ""

    assert gh.knowledge_stream_path("/api/knowledge/documents/abc/preview")
    assert gh.knowledge_stream_path("/api/knowledge/documents/abc/download")
    assert not gh.knowledge_stream_path("/api/knowledge/documents/abc")
    assert gh.redact_agent_tool_path("/internal/agent-tools/secret/mcp") == "/internal/agent-tools/[redacted]/mcp"
    assert gh.redact_agent_tool_path("/api/users") == "/api/users"


def test_binary_artifact_download_and_metadata(tmp_path):
    binary = tmp_path / "agent.bin"
    binary.write_bytes(b"payload-bytes")
    digest = hashlib.sha256(b"payload-bytes").hexdigest()

    request = _request(method="GET", query=b"metadata=1")
    metadata = binary_artifact.serve_binary_artifact(str(binary), "agent.bin", request)
    assert metadata.status_code == 200
    assert metadata.body.decode("utf-8") == '{"sha256":"' + digest + '"}'

    download = binary_artifact.serve_binary_artifact_response(str(binary), 'agent "one".bin', request=None)
    assert download.status_code == 200
    assert download.body == b"payload-bytes"
    assert download.headers["content-type"] == "application/octet-stream"
    assert download.headers["content-disposition"] == 'attachment; filename="agent \\"one\\".bin"'

    missing = binary_artifact.serve_binary_artifact(str(tmp_path / "missing.bin"), "missing.bin")
    assert missing.status_code == 404
    assert missing.body.decode("utf-8") == '{"error":"binary is not available"}'

    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    assert binary_artifact.serve_binary_artifact(str(empty), "empty.bin").status_code == 404


async def test_inflight_tracker_and_background_lifecycle():
    tracker = inflight.new_inflight_tracker()
    assert tracker.count() == 0
    done = tracker.add()
    done_second = tracker.add()
    assert tracker.count() == 2
    done()  # idempotent
    done()
    done_second()
    assert tracker.count() == 0
    await tracker.wait(timeout=0.05)

    events: list[str] = []

    class _Scheduler:
        def stop(self) -> None:
            events.append("stop")

    class _Controls:
        def hand_over(self) -> None:
            events.append("hand-over")

    background = inflight.Background(_Scheduler(), _Controls())
    assert not background.handed_over_to_successor()
    background.stop_claiming()
    background.stop_claiming()
    background.handed_over_event()
    assert background.handed_over_to_successor()
    background.stop()
    background.stop()
    assert events == ["stop", "hand-over"]

    gate = inflight.new_inflight_tracker()
    order: list[str] = []

    async def _gate() -> None:
        order.append("gate")

    def _fn() -> None:
        order.append("fn")

    await inflight.run_after_gate(_gate(), _fn)
    assert order == ["gate", "fn"]
    assert isinstance(gate, inflight.InflightTracker)
    assert inflight.inflight_tasks.count() == 0