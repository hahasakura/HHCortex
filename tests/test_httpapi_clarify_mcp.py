"""Clarification MCP helpers and read-only dispatch tests."""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from hhcortex import locale
from hhcortex.domain import models
from hhcortex.httpapi import new_server
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.assistant_mcp import AssistantMCPCall
from hhcortex.httpapi.clarify_mcp import (
    CLARIFY_DEFAULT_MODEL,
    clarify_gongfeng_project_path_from_url,
    clarify_mcp_call_write,
    clarify_mcp_write_name,
    hydrate_clarify_issue_from_text,
    strip_clarify_mcp_calls,
    wrap_clarify_tapd_call,
)
from hhcortex.httpapi.clarify_session import (
    ClarifyCommandOpts,
    prepare_clarify_command,
    prepare_clarify_command_with,
)
from hhcortex.httpapi.stream import StreamHandlers
from hhcortex.repo import open_test


@asynccontextmanager
async def _store() -> AsyncIterator[Any]:
    store = await open_test()
    try:
        yield store
    finally:
        await store.close()


def test_clarify_command_keeps_read_grep_glob() -> None:
    command = prepare_clarify_command(
        "codebuddy", CLARIFY_DEFAULT_MODEL, "prompt", "clarify-test", "af1", False
    )
    argv = list(command.argv)
    found_session = False
    found_resume = False
    found_no_persist = False
    for index, arg in enumerate(argv):
        if arg == "--tools" and index + 1 < len(argv):
            tools = argv[index + 1]
            assert tools in ("", "default"), f"--tools {tools!r} hides MCP"
        if arg == "--session-id" and index + 1 < len(argv) and argv[index + 1] == "af1":
            found_session = True
        if arg == "--resume":
            found_resume = True
        if arg == "--no-session-persistence":
            found_no_persist = True
        if arg == "--model" and index + 1 < len(argv):
            assert argv[index + 1] == CLARIFY_DEFAULT_MODEL
    assert found_session, argv
    assert not found_resume, argv
    assert not found_no_persist, argv


def test_prepare_clarify_command_submit_only_disallows_read() -> None:
    command = prepare_clarify_command_with(
        ClarifyCommandOpts(
            bin="codebuddy",
            model=CLARIFY_DEFAULT_MODEL,
            prompt="submit",
            run_id="clarify-test",
            session_id="af1",
            native=True,
            submit_only=True,
        )
    )
    argv = list(command.argv)
    assert "--disallowedTools" in argv, argv
    index = argv.index("--disallowedTools")
    denied = argv[index + 1] if index + 1 < len(argv) else ""
    assert "Read" in denied and "Grep" in denied, (denied, argv)


def test_prepare_clarify_command_resume_uses_resume_flag() -> None:
    command = prepare_clarify_command(
        "codebuddy", CLARIFY_DEFAULT_MODEL, "继续", "clarify-test", "af1", True
    )
    argv = list(command.argv)
    found_resume = any(
        arg == "--resume" and index + 1 < len(argv) and argv[index + 1] == "af1"
        for index, arg in enumerate(argv)
    )
    assert found_resume, argv
    assert "--session-id" not in argv, argv
    assert "--no-session-persistence" not in argv, argv


def test_strip_clarify_mcp_calls() -> None:
    parsed = {
        "summary": "need comments",
        "mcpCalls": [
            {
                "server": "tapd-p",
                "tool": "comments_get",
                "arguments": {"workspace_id": "101"},
            }
        ],
    }
    stripped = strip_clarify_mcp_calls(parsed)
    assert isinstance(stripped, dict)
    assert "mcpCalls" not in stripped
    assert stripped["summary"] == "need comments"


def test_wrap_clarify_tapd_call_keeps_long_ids() -> None:
    story_id = "1010000000100001332"
    got = wrap_clarify_tapd_call(
        AssistantMCPCall(
            server="tapd-p",
            tool="stories_get",
            arguments={
                "workspace_id": 10000000,
                "id": 1010000000100001332,
            },
        )
    )
    args = got.arguments.get("tool_args")
    assert isinstance(args, dict)
    assert str(args["id"]) == story_id
    assert str(args["workspace_id"]) == "10000000"


def test_wrap_clarify_tapd_call_uses_proxy() -> None:
    got = wrap_clarify_tapd_call(
        AssistantMCPCall(
            server="tapd-p",
            tool="comments_list",
            arguments={
                "workspace_id": "101",
                "entry_type": "story",
                "entry_id": "202",
            },
        )
    )
    assert got.tool == "proxy_execute_tool"
    assert got.arguments["tool_name"] == "comments_get"
    args = got.arguments.get("tool_args")
    assert isinstance(args, dict)
    assert args["entry_id"] == "202"
    assert "params" not in got.arguments


def test_wrap_clarify_tapd_call_rewrites_params_to_tool_args() -> None:
    story_id = "1010000000100001332"
    got = wrap_clarify_tapd_call(
        AssistantMCPCall(
            server="tapd-p",
            tool="proxy_execute_tool",
            arguments={
                "tool_name": "stories_get",
                "params": {
                    "workspace_id": 10000000,
                    "id": 1010000000100001332,
                    "limit": 1,
                },
            },
        )
    )
    assert got.tool == "proxy_execute_tool"
    assert "params" not in got.arguments
    args = got.arguments.get("tool_args")
    assert isinstance(args, dict)
    assert str(args["id"]) == story_id
    assert str(args["workspace_id"]) == "10000000"


def test_clarify_mcp_rejects_writes() -> None:
    write_call = wrap_clarify_tapd_call(
        AssistantMCPCall(tool="comments_create", arguments={"description": "x"})
    )
    assert clarify_mcp_call_write("tapd", write_call) is True
    read_call = wrap_clarify_tapd_call(
        AssistantMCPCall(tool="comments_get", arguments={"entry_id": "1"})
    )
    assert clarify_mcp_call_write("tapd", read_call) is False
    assert clarify_mcp_write_name("saveDocument") is True
    assert clarify_mcp_write_name("create_issue_note") is True


def test_hydrate_clarify_issue_from_draft_text() -> None:
    tapd = models.Issue(
        title="x",
        description="见 https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100000555",
    )
    hydrate_clarify_issue_from_text(tapd)
    assert tapd.source == "tapd"
    assert tapd.external_ref is not None
    assert tapd.external_ref.external_id == "1010000000100000555"
    gf = models.Issue(
        title="x",
        description="见 https://git.example.com/gslb/gslbweb/-/issues/18",
    )
    hydrate_clarify_issue_from_text(gf)
    assert gf.source == "gongfeng"
    assert gf.external_ref is not None
    assert gf.external_ref.external_iid == 18
    assert (
        clarify_gongfeng_project_path_from_url(gf.external_ref.external_url)
        == "gslb/gslbweb"
    )


async def test_clarify_mcp_instructions_require_tapd_comments() -> None:
    async with _store() as store:
        user = await store.users.user_by_login_name("demo-owner")
        assert user is not None
        await store.catalog.put_mcp_server(
            models.MCPServerDefinition(
                id="mcp-70-project-platform",
                name="TAPD MCP",
                project_id="platform",
                market_id="70",
                scope="project",
                transport="http",
                url="https://example.test/tapd",
            )
        )
        await store.catalog.put_mcp_server(
            models.MCPServerDefinition(
                id="mcp-wiki-project-platform",
                name="Wiki",
                project_id="platform",
                market_id="58",
                scope="project",
                transport="http",
                url="https://example.test/wiki",
            )
        )
        handler = StreamHandlers(new_server(store=store, engine=None, docker_ready=False))
        issue = models.Issue(
            project_id="platform",
            source="tapd",
            title="读评论",
            description="方案见 https://wiki.example.com/pages/viewpage.action?pageId=999001",
            external_ref=models.ExternalRef(
                source="tapd",
                external_id="1010000000100000555",
                external_type="story",
                external_url="https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100000555",
            ),
        )
        prompt = await handler.clarify_mcp_instructions(locale.CHINESE, issue, user, False)
        for want in (
            "submit_clarification",
            "tapd__proxy_execute_tool",
            "comments_get",
            "stories_get",
            "Wiki（id=mcp-wiki-project-platform",
            "其他已安装的 HTTP MCP",
        ):
            assert want in prompt, (want, prompt)
        assert "getDocument" not in prompt
        assert "docid=" not in prompt
        assert "mcpCalls" not in prompt

        empty = await handler.clarify_mcp_instructions(
            locale.CHINESE,
            models.Issue(project_id="platform", source="local", title="x"),
            user,
            False,
        )
        assert "comments_get" not in empty

        draft = models.Issue(
            project_id="platform",
            title="新建",
            description="参考 https://tapd.example.com/tapd_fe/10000000/story/detail/1010000000100000555",
        )
        hydrate_clarify_issue_from_text(draft)
        draft_prompt = await handler.clarify_mcp_instructions(
            locale.CHINESE, draft, user, False
        )
        for want in ("stories_get", "comments_get", "1010000000100000555"):
            assert want in draft_prompt, (want, draft_prompt)

        plain_draft = await handler.clarify_mcp_instructions(
            locale.CHINESE,
            models.Issue(project_id="platform", title="纯新建"),
            user,
            False,
        )
        assert "尚未建单的需求草稿" in plain_draft
        assert "先静默读取原单和评论" not in plain_draft

        resumed = await handler.clarify_mcp_instructions(
            locale.CHINESE, issue, user, True
        )
        assert "先静默读取原单和评论" not in resumed
        assert "不要再重拉原单和评论" in resumed

        native = await handler.clarify_mcp_instructions(
            locale.CHINESE, issue, user, False
        )
        assert "mcpCalls" not in native
        assert "不要输出 JSON" not in native
        assert '{"tool_name"' not in native
        assert "submit_clarification" in native
        assert "tapd__proxy_execute_tool" in native


async def test_clarify_mcp_instructions_read_tapd_task() -> None:
    async with _store() as store:
        user = await store.users.user_by_login_name("demo-owner")
        assert user is not None
        await store.catalog.put_mcp_server(
            models.MCPServerDefinition(
                id="tapd-task",
                name="TAPD MCP",
                project_id="platform",
                market_id="70",
                scope="project",
                transport="http",
                url="https://example.test/tapd",
            )
        )
        issue = models.Issue(
            project_id="platform",
            source="tapd",
            external_ref=models.ExternalRef(
                source="tapd",
                external_id="1010000000100001332",
                external_type="task",
                external_url="https://tapd.example.com/tapd_fe/10000000/task/detail/1010000000100001332",
            ),
        )
        handler = StreamHandlers(new_server(store=store, engine=None, docker_ready=False))
        prompt = await handler.clarify_mcp_instructions(locale.CHINESE, issue, user, False)
        for want in (
            "tool_name=tasks_get",
            "tool_args.entry_type=task",
            "tool_args.entry_id=1010000000100001332",
            "tool_args.workspace_id=10000000",
        ):
            assert want in prompt, (want, prompt)
        assert "tool_name=stories_get" not in prompt
        assert "tool_name=bugs_get" not in prompt

        call = wrap_clarify_tapd_call(
            AssistantMCPCall(
                tool="tasks_list",
                arguments={
                    "workspace_id": 10000000,
                    "id": 1010000000100001332,
                },
            )
        )
        args = call.arguments.get("tool_args")
        assert isinstance(args, dict)
        assert call.tool == "proxy_execute_tool"
        assert call.arguments["tool_name"] == "tasks_get"
        assert args["id"] == "1010000000100001332"
        assert clarify_mcp_write_name("tasks_update") is True


async def test_clarify_mcp_instructions_require_gongfeng_issue() -> None:
    async with _store() as store:
        user = await store.users.user_by_login_name("demo-owner")
        assert user is not None
        await store.catalog.put_mcp_server(
            models.MCPServerDefinition(
                id="mcp-61-project-platform",
                name="Gongfeng MCP",
                project_id="platform",
                market_id="61",
                scope="project",
                transport="http",
                url="https://example.test/gf",
            )
        )
        await store.catalog.put_repository(
            models.Repository(
                id="repo-gf",
                project_id="platform",
                name="svc",
                gongfeng_project_id="dns/svc",
            )
        )
        handler = StreamHandlers(new_server(store=store, engine=None, docker_ready=False))
        issue = models.Issue(
            project_id="platform",
            source="gongfeng",
            kind="issue",
            repository_id="repo-gf",
            external_ref=models.ExternalRef(
                source="gongfeng",
                external_id="88",
                external_iid=12,
                external_type="issue",
            ),
        )
        prompt = await handler.clarify_mcp_instructions(locale.CHINESE, issue, user, False)
        for want in (
            "get_issue_detail",
            "get_issue_notes",
            "dns/svc",
            "issue_iid=12",
            "issue_id=88",
        ):
            assert want in prompt, (want, prompt)


class _FakeGateway:
    def __init__(self) -> None:
        self.tools: list[str] = []
        self.requests: list[dict[str, Any]] = []
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length)
                try:
                    req = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    req = {}
                gateway.requests.append(req)
                method = str(req.get("method", "") or "")
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                if method == "tools/call":
                    name = str(params.get("name", "") or "")
                    args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                    inner = str(args.get("tool_name", "") or "")
                    gateway.tools.append(name)
                    result: Any = {
                        "content": [{"type": "text", "text": "ok " + inner}]
                    }
                else:
                    result = {}
                payload = {
                    "jsonrpc": "2.0",
                    "id": req.get("id", 1),
                    "result": result,
                }
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


async def test_dispatch_clarify_mcp_call_read_only_tapd() -> None:
    gateway = _FakeGateway()
    try:
        async with _store() as store:
            user = await store.users.user_by_login_name("demo-owner")
            assert user is not None
            await store.catalog.put_mcp_server(
                models.MCPServerDefinition(
                    id="tapd-p",
                    name="TAPD",
                    project_id="platform",
                    market_id="70",
                    scope="project",
                    transport="http",
                    url=gateway.url,
                )
            )
            server = new_server(store=store, engine=None, docker_ready=False)
            handler = StreamHandlers(server)
            asst = AssistantHandlers(server)
            got, err = await handler.dispatch_clarify_mcp_call(
                asst,
                user,
                "platform",
                AssistantMCPCall(
                    server="tapd-p",
                    tool="comments_get",
                    arguments={
                        "workspace_id": "101",
                        "entry_type": "story",
                        "entry_id": "202",
                    },
                ),
                None,
            )
            assert err is None, err
            assert "ok comments_get" in got
            _, write_err = await handler.dispatch_clarify_mcp_call(
                asst,
                user,
                "platform",
                AssistantMCPCall(
                    server="tapd-p",
                    tool="comments_create",
                    arguments={"description": "nope"},
                ),
                None,
            )
            assert write_err is not None
            assert "只读" in str(write_err)
    finally:
        gateway.close()
