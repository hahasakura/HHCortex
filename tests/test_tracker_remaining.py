"""Additional tracker edge-case tests.

Coverage audit against the existing ``tests/test_tracker*.py`` modules:

- Created-record decoding overlaps ``test_tracker_service_helpers.py::test_decode_created_record``; this file adds exact error parity and JSON syntax context cases, including quote-formatting parity.
- Gongfeng MR payload order/stop/caller cases overlap existing visitor/caller tests; additions cover null data, wrapped-list validation skipping invalid ``items``, multi-shape visit ordering, duplicate IID dedupe and reopened open-MR lookup.
- Gongfeng synced issue cases overlap existing mapping tests; additions cover new opened defaults (todo/medium/number/URL) and existing zero-number preservation.
- MCP client integration cases use in-process ``httpx.MockTransport`` instead of a live gateway.
- Other portable tracker test files are covered by existing ``tests/test_tracker_*.py`` modules; live GitHub and TAPD task probes remain opt-in skips.
"""

from __future__ import annotations

import datetime as dt
import json

import httpx
import pytest

from hhcortex.domain import models
from hhcortex.mcpclient import MCPError
from hhcortex.tracker import (
    DecodeError,
    GongfengIssue,
    MCPClient,
    decode_created_record,
    decode_gongfeng_issue,
    decode_tapd_story,
    gongfeng_synced_issue,
    parse_gongfeng_mr_details,
    parse_gongfeng_mr_records,
    parse_gongfeng_open_mr,
    visit_gongfeng_mr_payload,
)


async def test_mcp_client_handshake_auth_and_tool_call():
    events: list[tuple[str, object]] = []
    initialized = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal initialized
        auth = request.headers.get("Authorization", "")
        events.append(("auth", auth))
        if auth != "Bearer test-token":
            return httpx.Response(401, content=b"unauthorized")
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method", "")
        request_id = payload.get("id", 0)
        events.append(("method", method))
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "serverInfo": {"name": "mock", "version": "1"},
                    },
                },
            )
        if method == "notifications/initialized":
            initialized = True
            return httpx.Response(202)
        if method == "tools/call":
            params = payload.get("params") or {}
            events.append(("tool", params.get("name"), params.get("arguments"), initialized))
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": '{"items":[{"id":"1"}]}'}
                        ]
                    },
                },
            )
        raise AssertionError(f"unexpected method {method!r}")

    client = MCPClient(
        "http://mcp.test/rpc", {"Authorization": "Bearer test-token"}
    ).with_transport(httpx.MockTransport(handler))
    async with client:
        got = await client.call_tool("search_project_issues", {"project_id": 7})
    assert got == '{"items":[{"id":"1"}]}'
    assert ("method", "initialize") in events
    assert ("method", "notifications/initialized") in events
    assert ("tool", "search_project_issues", {"project_id": 7}, True) in events
    auth_values = [event[1] for event in events if event[0] == "auth"]
    assert auth_values
    assert all(value == "Bearer test-token" for value in auth_values)


async def test_mcp_client_reads_sse_response_and_tool_errors():
    tool_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tool_calls
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method", "")
        request_id = payload.get("id", 0)
        if method == "notifications/initialized":
            return httpx.Response(202)
        headers = {"Content-Type": "text/event-stream"}
        if method == "initialize":
            event = {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"protocolVersion": "2024-11-05"},
            }
            body = "event: message\ndata: " + json.dumps(event) + "\n\n"
            return httpx.Response(200, headers=headers, content=body.encode())
        if method == "tools/call":
            tool_calls += 1
            if tool_calls == 1:
                event = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [{"type": "text", "text": "boom"}],
                        "isError": True,
                    },
                }
            else:
                event = {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32000, "message": "gateway failed"},
                }
            body = "event: message\ndata: " + json.dumps(event) + "\n\n"
            return httpx.Response(200, headers=headers, content=body.encode())
        raise AssertionError(f"unexpected method {method!r}")

    client = MCPClient("http://mcp.test/rpc", None).with_transport(
        httpx.MockTransport(handler)
    )
    async with client:
        with pytest.raises(MCPError) as exc_info:
            await client.call_tool("broken", None)
        assert str(exc_info.value) == "mcp tool broken: boom"
        with pytest.raises(MCPError) as exc_info:
            await client.call_tool("broken-rpc", None)
        assert (
            str(exc_info.value)
            == "mcp tool broken-rpc error [-32000]: gateway failed"
        )


def test_decode_created_record_failures_match_go_object_error():
    cases = {
        "empty array": (
            "[]",
            "json: cannot unmarshal array into Go value of type "
            "tracker.gongfengIssue",
        ),
        "invalid json": (
            "not json",
            "invalid character 'o' in literal null (expecting 'u')",
        ),
        "scalar": (
            '"created"',
            "json: cannot unmarshal string into Go value of type "
            "tracker.gongfengIssue",
        ),
        "object field type": (
            '{"id":"7"}',
            "json: cannot unmarshal string into Go struct field "
            "gongfengIssue.id of type int",
        ),
    }
    for name, (raw, want) in cases.items():
        gi, err = decode_created_record(raw, decode_gongfeng_issue, "gongfengIssue")
        assert err is not None, name
        assert str(err) == want, name
        assert (gi.id, gi.iid, gi.title) == (0, 0, ""), name


def test_decode_created_record_json_syntax_context():
    cases = {
        "empty input": ("", "unexpected end of JSON input"),
        "truncated literal": ("tru", "unexpected end of JSON input"),
        "wrong literal char": (
            "nulx",
            "invalid character 'x' in literal null (expecting 'l')",
        ),
        "trailing object": (
            "{}{}",
            "invalid character '{' after top-level value",
        ),
        "invalid object key": (
            "{bad}",
            "invalid character 'b' looking for beginning of object key string",
        ),
        "non-finite literal": (
            "NaN",
            "invalid character 'N' looking for beginning of value",
        ),
    }
    for name, (raw, want) in cases.items():
        gi, err = decode_created_record(raw, decode_gongfeng_issue, "gongfengIssue")
        assert err is not None, name
        assert str(err) == want, name
        assert (gi.id, gi.iid, gi.title) == (0, 0, ""), name


def test_decoder_type_errors_match_go_struct_fields():
    with pytest.raises(DecodeError) as exc_info:
        decode_gongfeng_issue({"iid": "3"})
    assert (
        str(exc_info.value)
        == "json: cannot unmarshal string into Go struct field "
        "gongfengIssue.iid of type int"
    )
    with pytest.raises(DecodeError) as exc_info:
        decode_gongfeng_issue({"title": 7})
    assert (
        str(exc_info.value)
        == "json: cannot unmarshal number into Go struct field "
        "gongfengIssue.title of type string"
    )
    with pytest.raises(DecodeError) as exc_info:
        decode_tapd_story({"id": 7})
    assert (
        str(exc_info.value)
        == "json: cannot unmarshal number into Go struct field "
        "tapdStory.id of type string"
    )


def test_gongfeng_mr_payload_edge_shapes_and_dedupe():
    def visited(raw: str):
        out: list[list[int]] = []

        def visit(items):
            out.append([item.iid for item in items])
            return False

        visit_gongfeng_mr_payload(raw, visit)
        return out

    assert visited('{"data": null}') == [[], [0], [], [0]]
    assert visited('{"data":[{"iid":1}],"items":[1]}') == [[0]]
    assert visited('{"data":[{"iid":1}],"items":[{"iid":2}]}') == [
        [1],
        [2],
        [0],
    ]
    assert visited('{"items":null}') == [[], [0]]

    duplicate_raw = (
        '{"data":[{"iid":1},{"iid":1}],"items":[{"iid":2},{"iid":1}]}'
    )
    assert visited(duplicate_raw) == [[1, 1], [2, 1], [0]]
    records = parse_gongfeng_mr_records(duplicate_raw)
    assert [item.iid for item in records] == [1, 2]

    reopened = (
        '{"data":[{"id":5,"iid":9,"state":"reopened",'
        '"target_branch":"Release"}]}'
    )
    assert parse_gongfeng_mr_details(reopened, 9) == (
        "reopened",
        "Release",
        None,
    )
    assert parse_gongfeng_open_mr(reopened, "release") == (5, 9, True)
    assert parse_gongfeng_open_mr(reopened, "main") == (0, 0, False)


def test_gongfeng_synced_issue_opened_defaults_and_found_zero_number():
    repo = models.Repository(
        id="repo-1",
        project_id="proj-1",
        web_url="https://git.example.com/group/app/",
    )
    before = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    gi = GongfengIssue(
        id=9003,
        iid=44,
        title="opened title",
        description="opened desc",
        state="opened",
        created_at="2026-01-02T03:04:05Z",
    )
    issue = gongfeng_synced_issue(repo, gi, models.Issue(), False)
    assert issue.id == "gf-repo-1-44"
    assert issue.number == 44
    assert issue.status == "todo"
    assert issue.close_source == ""
    assert issue.priority == "medium"
    assert issue.created_at == dt.datetime(2026, 1, 2, 3, 4, 5)
    assert issue.updated_at >= before
    assert issue.external_ref is not None
    assert issue.external_ref.external_id == "9003"
    assert issue.external_ref.external_iid == 44
    assert issue.external_ref.external_state == "opened"
    assert issue.external_ref.external_url == (
        "https://git.example.com/group/app/issues/44"
    )

    created = dt.datetime(2025, 5, 6, 7, 8, 9)
    existing = models.Issue(
        id="local-zero",
        number=0,
        status="in_progress",
        automation_state="eligible",
        created_at=created,
        assignee_user_id=3,
    )
    remote = GongfengIssue(
        id=9004, iid=45, title="remote title", state="opened"
    )
    synced = gongfeng_synced_issue(repo, remote, existing, True)
    assert synced.id == "local-zero"
    assert synced.number == 0
    assert synced.status == "in_progress"
    assert synced.close_source == ""
    assert synced.automation_state == "eligible"
    assert synced.created_at == created
    assert synced.assignee_user_id == 3
    assert synced.title == "remote title"
    assert synced.priority == "medium"
    assert synced.external_ref is not None
    assert synced.external_ref.external_iid == 45
    assert synced.external_ref.external_state == "opened"
    assert synced.external_ref.external_url == (
        "https://git.example.com/group/app/issues/45"
    )
