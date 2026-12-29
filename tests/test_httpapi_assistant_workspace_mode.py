"""HTTP API assistant workspace-mode tests.

Covered scenarios include workspace prompt shallow-clone guidance in Chinese and English, runtime mode event filtering, repository prompt refresh and URL sanitization, Git path preservation, large catalog staging/rebuild, catalog filtering, native approval reads vs effects, approval modes, redacted approval-card JSON, native external write classification, live generation handoff recording, gateway alias recognition, subagent turn control and pending approval speaker waits.

Documented gaps:
- The gateway ``tools/call`` RPC and ``AgentToolSession.rotate_mode`` token rotation are not present, so the catalog test covers filtering only.
- Encoded CLI argument gateway restrictions depend on the missing gateway call path.
- Python has no ``conversation_input_files`` walker; the staged attachment test verifies ``conversation_asset`` acceptance and AgentCLI command construction instead. Launching a real Unix ``true`` binary is skipped on Windows.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import shutil
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hhcortex.domain import models
from hhcortex.httpapi import (
    assistant_native_approval,
    assistant_native_external,
)
from hhcortex.httpapi import server as server_module
from hhcortex.httpapi.agent_tool_catalog import build_catalog
from hhcortex.httpapi.agent_tool_session import AgentToolSession, agent_tool_sessions
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.assistant_approval_review import AssistantApprovalReview
from hhcortex.httpapi.assistant_generation_recorder import new_assistant_generation_recorder
from hhcortex.httpapi.assistant_subagents import SUBAGENT_BLOCKED_TOOLS
from hhcortex.httpapi.assistant_workspace_mode import (
    WORKSPACE_REPOSITORY_HEADING,
    AssistantModeEventFilter,
    agent_tool_session_instructions,
)
from hhcortex.httpapi.assistant_workspace_open import (
    project_repository_hints,
    workspace_repository_hints,
)
from hhcortex.httpapi.assistant_write import (
    ASSISTANT_APPROVAL_ASSISTED,
    ASSISTANT_APPROVAL_AUTO,
    ASSISTANT_APPROVAL_CONFIRM,
    assistant_exec_mode_for_approval,
)
from hhcortex.repo import open_test
from hhcortex.runtime import provider_agentcli
from hhcortex.runtime.conversation_assets import conversation_asset


@asynccontextmanager
async def _workbench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Any, Any, Any]]:
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(tmp_path / "sessions"))
    store = await open_test()
    try:
        await store.users.put_user(
            models.User(
                login_name="workbench-owner",
                chinese_name="Workbench Owner",
                code_buddy_api_key="test-only",
            )
        )
        owner = await store.users.user_by_login_name("workbench-owner")
        await store.projects.put_project(
            models.Project(id="workbench", name="Workbench", owner_id=owner.id)
        )
        server = server_module.new_server(store=store, docker_ready=False)
        handler = AssistantHandlers(server)
        yield store, owner, handler
    finally:
        await store.close()


def _ctx(generation_id: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        assistant_control_scope={"generationId": generation_id},
        cancelled=False,
    )


async def _create_conversation(store: Any, owner: Any) -> Any:
    session = models.AssistantSession(
        id="conv-1",
        user_id=owner.id,
        project_id="workbench",
        workspace_run_id="workspace-run",
    )
    await store.assistant.put_assistant_session(owner.id, session)
    return session


async def _begin_generation(
    store: Any, owner: Any, session_id: str, generation_id: str
) -> Any:
    generation = models.AssistantGeneration(
        id=generation_id,
        session_id=session_id,
        user_id=owner.id,
        actor_id=owner.id,
        status="running",
    )
    await store.assistant.begin_assistant_generation(generation)
    return generation


# ---------------------------------------------------------------------------
# Prompts, mode event filter and repository catalog


def test_workspace_prompt_guides_shallow_clones() -> None:
    for lang, branch in (("zh", "<新分支>"), ("en", "<new-branch>")):
        session = AgentToolSession(runtime_mode="workspace", ctx={"lang": lang})
        prompt = agent_tool_session_instructions(session)
        for command in (
            "git clone --depth=1",
            "git fetch --unshallow origin",
            "git remote set-branches --add origin " + branch,
        ):
            assert command in prompt, (lang, command)


def test_runtime_mode_switch_does_not_narrate_internal_handoff() -> None:
    session = AgentToolSession()
    event_filter = AssistantModeEventFilter()
    assert event_filter.visible(
        session, {"kind": "answer", "text": "task progress"}
    )
    assert event_filter.visible(
        session,
        {
            "kind": "tool",
            "id": "workspace-open",
            "tool": "workbench_workspace_open",
        },
    )
    session.request_mode("workspace")
    for kind in ("answer", "text", "thinking", "thinkingStart", "status"):
        assert not event_filter.visible(session, {"kind": kind, "text": "internal transition"})
    assert event_filter.visible(session, {"kind": "toolDone", "id": "workspace-open"})
    for event in (
        {"kind": "tool", "id": "old-write", "tool": "workbench_workspace_write"},
        {"kind": "toolDone", "id": "old-write", "failed": True},
        {"kind": "toolDone", "id": "workspace-open"},
    ):
        assert not event_filter.visible(session, event), event
    session.request_mode("")
    assert event_filter.visible(
        session, {"kind": "tool", "id": "native-write", "tool": "Write"}
    )
    assert event_filter.visible(session, {"kind": "toolDone", "id": "native-write"})


async def test_workspace_repository_prompt_refreshes_only_when_needed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, owner, handler):
        await store.projects.put_project(
            models.Project(id="another-project", name="Another project", owner_id=owner.id)
        )
        for repository in (
            models.Repository(
                id="other-repo",
                name="Other project repo",
                project_id="another-project",
                clone_url="https://git.example.com/other/repo.git",
            ),
            models.Repository(
                id="old-repo",
                name="Old repo",
                project_id="workbench",
                clone_url=(
                    "https://old-user:fixture-password@git.example.com/team/old.git"
                    "?signature=clone-query-fixture#clone-fragment-fixture"
                ),
                default_branch="develop",
            ),
        ):
            await store.catalog.put_repository(repository)
        project = await store.projects.project("workbench")
        project.default_repository_id = "old-repo"
        await store.projects.put_project(project)

        session = AgentToolSession(project_id="workbench", workspace_run_id="first-workspace")
        root = str(tmp_path / "root")

        async def render(session_arg: Any, known: str) -> tuple[str, str]:
            prompt, next_hash, err = await handler.workspace_repository_prompt(
                session_arg, root, known, 0
            )
            assert err is None, err
            return prompt, next_hash

        def repositories(prompt: str) -> list[dict[str, Any]]:
            assert prompt.startswith(WORKSPACE_REPOSITORY_HEADING), prompt
            return json.loads(prompt[len(WORKSPACE_REPOSITORY_HEADING) :])

        want = {
            "id": "old-repo",
            "name": "Old repo",
            "cloneUrl": "https://git.example.com/team/old.git",
            "defaultBranch": "develop",
            "projectDefault": True,
        }
        prompt, first_hash = await render(session, "")
        got = repositories(prompt)
        assert first_hash != ""
        assert len(got) == 1 and got[0] == want
        prompt, hash_value = await render(session, first_hash)
        assert prompt == "" and hash_value == ""

        await store.catalog.delete_repository("other-repo")
        prompt, hash_value = await render(session, first_hash)
        assert prompt == "" and hash_value == ""

        await store.catalog.put_repository(
            models.Repository(
                id="new-repo",
                name="New repo",
                project_id="workbench",
                clone_url="git@git.example.com:team/new.git",
            )
        )
        prompt, updated_hash = await render(session, first_hash)
        got = repositories(prompt)
        assert updated_hash != "" and updated_hash != first_hash
        assert len(got) == 2
        assert got[0]["id"] == "new-repo" and not got[0].get("projectDefault")
        assert got[1] == want

        project.default_repository_id = "new-repo"
        await store.projects.put_project(project)
        prompt, default_hash = await render(session, updated_hash)
        got = repositories(prompt)
        assert default_hash != "" and default_hash != updated_hash
        assert len(got) == 2
        assert got[0].get("projectDefault") is True and not got[1].get("projectDefault")

        session.workspace_run_id = "second-workspace"
        prompt, switched_hash = await render(session, default_hash)
        assert switched_hash != "" and switched_hash != default_hash
        assert len(repositories(prompt)) == 2

        for repo_id in ("old-repo", "new-repo"):
            await store.catalog.delete_repository(repo_id)
        prompt, empty_hash = await render(session, switched_hash)
        assert empty_hash != "" and empty_hash != switched_hash
        assert prompt == WORKSPACE_REPOSITORY_HEADING + "[]\n"

        prompt, hash_value = await render(AgentToolSession(), "")
        assert prompt == "" and hash_value == ""


def test_workspace_repository_hints_strip_url_secrets() -> None:
    hints = project_repository_hints(
        [
            models.Repository(
                id="ssh",
                name="A",
                project_id="p",
                clone_url=(
                    "ssh://git:fixture-password@git.example.test:2222/team/repo.git"
                    "?signature=fixture#marker"
                ),
            ),
            models.Repository(
                id="web",
                name="B",
                project_id="p",
                web_url=(
                    "https://fixture-user@git.example.test/team/repo%20name"
                    "?signature=fixture#marker"
                ),
            ),
            models.Repository(
                id="scp",
                name="C",
                project_id="p",
                clone_url="git@git.example.test:team/repo.git",
            ),
        ],
        "p",
        "",
    )
    assert len(hints) == 3
    assert hints[0]["cloneUrl"] == "ssh://git@git.example.test:2222/team/repo.git"
    assert hints[1]["webUrl"] == "https://git.example.test/team/repo%20name"
    assert hints[2]["cloneUrl"] == "git@git.example.test:team/repo.git"


def test_workspace_repository_hints_preserve_git_paths() -> None:
    for path in (
        "/srv/repos/billing#core.git",
        "./billing?core.git",
        "file:///srv/repos/billing#core?.git",
        "git@git.example.test://srv/repos/billing#core?.git",
    ):
        hints = project_repository_hints(
            [models.Repository(id="billing", name="Billing", project_id="p", clone_url=path)],
            "p",
            "",
        )
        assert len(hints) == 1 and hints[0]["cloneUrl"] == path, (path, hints)


async def test_large_workspace_repository_catalog_reachable_on_resume_and_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, _owner, handler):
        for i in range(1000):
            suffix = f"{i:04d}"
            await store.catalog.put_repository(
                models.Repository(
                    id="repo-" + suffix,
                    name="collaboration-component-" + suffix,
                    project_id="workbench",
                    clone_url=(
                        "https://git.example.test/tools/collaboration-platform/component-"
                        + suffix
                        + ".git?signature=fixture"
                    ),
                    default_branch="main",
                )
            )
        project = await store.projects.project("workbench")
        project.default_repository_id = "repo-0000"
        await store.projects.put_project(project)
        hints = await workspace_repository_hints(store, "workbench")
        size = len(
            json.dumps(hints, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        assert size >= 128 << 10, size

        root = tmp_path / "root"
        rel = "attachments/workspace-repositories.jsonl"
        path = root / "attachments" / "workspace-repositories.jsonl"
        session = AgentToolSession(project_id="workbench", workspace_run_id="workspace")
        turn = "读取目标仓库，然后告诉我当前分支"

        from hhcortex.httpapi.assistant_conversation_attachments import (
            write_conversation_attachments,
        )

        async def render(known: str, count: int) -> tuple[str, str]:
            await write_conversation_attachments(
                str(root), SimpleNamespace(attachment_ids={}, attachment_owners={})
            )
            prompt, next_hash, err = await handler.workspace_repository_prompt(
                session, str(root), known, len(turn.encode("utf-8"))
            )
            assert err is None, err
            data = path.read_text(encoding="utf-8")
            lines = data.strip().splitlines()
            assert len(lines) == count and "signature=" not in data
            for line in lines:
                hint = json.loads(line)
                assert hint.get("cloneUrl"), line
                assert bool(hint.get("projectDefault", False)) == (
                    hint["id"] == project.default_repository_id
                )
            return prompt, next_hash

        prompt, first = await render("", 1000)
        quoted_path = json.dumps(str(path), ensure_ascii=False)
        assert first != "" and quoted_path in prompt

        binary = shutil.which("true")
        for kind in ("cursor", "pi", "agy"):
            command = provider_agentcli.agent_cli_command(
                kind,
                SimpleNamespace(
                    binary=binary if sys.platform != "win32" and binary else sys.executable,
                    prompt=prompt + turn,
                    chat=True,
                    workspace=True,
                ),
            )
            assert command is not None
            if sys.platform != "win32":
                assert binary, "true binary missing"
                await asyncio.to_thread(subprocess.run, command.argv, check=True)

        allowed, rewrite = conversation_asset(rel)
        assert allowed and not rewrite and path.is_file()

        prompt, hash_value = await render(first, 1000)
        assert prompt == "" and hash_value == ""

        await store.catalog.put_repository(
            models.Repository(
                id="new-repo",
                name="New repo",
                project_id="workbench",
                clone_url="https://git.example.test/team/new.git",
            )
        )
        prompt, refreshed = await render(first, 1001)
        assert refreshed != "" and refreshed != first and quoted_path in prompt

        prompt, rebuilt = await render("", 1001)
        assert rebuilt == refreshed and quoted_path in prompt


async def test_workspace_catalog_stays_restricted_to_workspace_integrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The gateway also drives tools/list + tools/call and rotates the session token
    # to reject the old capability; Python lacks the gateway RPC and rotate_mode.
    async with _workbench(tmp_path, monkeypatch) as (store, owner, handler):
        session = AgentToolSession(
            mode="assistant",
            user_id=owner.id,
            user=owner,
            chat_owner_id=owner.id,
            chat_session_id="conv-1",
            project_id="workbench",
            runtime_mode="workspace",
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1),
            ctx=_ctx(),
        )
        agent_tool_sessions.create(session)
        try:
            catalog = await build_catalog(handler, session.ctx, session)
            names = {item.name for item in catalog}
            for name in (
                "agents_save",
                "workflows_save",
                "submit_assistant_reply",
                "workbench_workspace_write",
                "workbench_workspace_command",
                "workbench_workspace_open",
                "workbench_workspace_tree",
                "workbench_workspace_submit_mr",
                "workbench_github_pr_create",
                "workbench_attachment_read",
                "workbench_workspace_attach",
                "workbench_delivery_register",
            ):
                assert name not in names, name
            for name in ("workbench_platform_mode", "workbench_publish_artifact"):
                assert name in names, name
        finally:
            session.close()


# ---------------------------------------------------------------------------
# Native approval policy, redaction and external write classifier


async def test_native_approval_allows_platform_reads_and_rejects_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (_store, owner, handler):
        ctx = _ctx()
        session = AgentToolSession(
            user_id=owner.id,
            user=owner,
            chat_owner_id=owner.id,
            chat_session_id="conv-1",
            runtime_mode="platform",
            ctx=ctx,
        )

        async def approve(payload: dict[str, Any]) -> Any:
            return await assistant_native_approval.approve_native_tool(
                handler, ctx, session, json.dumps(payload)
            )

        assert (await approve({"name": "Read", "input": {"path": "SKILL.md"}})).allow
        assert (
            await approve(
                {
                    "name": "ReadMediaFile",
                    "input": {"path": "attachments/example/image.png"},
                }
            )
        ).allow
        assert not (
            await approve({"name": "Bash", "input": {"command": "echo unsafe"}})
        ).allow


async def test_workspace_native_tools_run_without_review_in_every_approval_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, owner, handler):
        generation = await _begin_generation(store, owner, "conv-1", "native-generation")
        ctx = _ctx(generation.id)
        reviewer_calls: list[Any] = []

        def reviewer(
            _review_ctx: Any, _tool: str, _description: str, _args: Any
        ) -> AssistantApprovalReview:
            reviewer_calls.append(_tool)
            return AssistantApprovalReview()

        session = AgentToolSession(
            token="native-phase",
            user_id=owner.id,
            user=owner,
            chat_owner_id=owner.id,
            chat_session_id="conv-1",
            runtime_mode="workspace",
            ctx=ctx,
            approval_reviewer=reviewer,
        )

        async def approve(payload: dict[str, Any], ctx_value: Any = ctx) -> Any:
            return await assistant_native_approval.approve_native_tool(
                handler, ctx_value, session, json.dumps(payload)
            )

        for mode in (
            ASSISTANT_APPROVAL_CONFIRM,
            ASSISTANT_APPROVAL_ASSISTED,
            ASSISTANT_APPROVAL_AUTO,
        ):
            session.exec_mode = assistant_exec_mode_for_approval(mode)
            for payload in (
                {"id": "read", "name": "Read", "input": {"path": "note.txt"}},
                {
                    "id": "write",
                    "name": "Write",
                    "input": {"path": "note.txt", "content": "edit"},
                },
                {"id": "patch", "name": "apply_patch", "input": {"patch": "*** Begin Patch"}},
                {"id": "shell", "name": "Bash", "input": {"command": "pwd && npm test"}},
            ):
                result = await approve(payload)
                assert result.allow and not result.pending, (mode, payload, result)
        assert reviewer_calls == []
        assert await store.assistant.pending_native_approvals(owner.id, "conv-1") == []

        input_payload = {"name": "Bash", "input": {"command": "pwd"}}
        session.native_phase_closed = True
        assert not (await approve(input_payload)).allow
        session.native_phase_closed = False
        await store.assistant.cancel_assistant_generation(
            owner.id, "conv-1", generation.id
        )
        assert not (await approve(input_payload)).allow
        ctx.cancelled = True
        assert not (await approve(input_payload)).allow
        context = _ctx(generation.id)
        assert not (await approve(input_payload, context)).allow


async def test_workspace_external_writes_follow_approval_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, owner, handler):
        generation = await _begin_generation(store, owner, "conv-1", "external-generation")
        ctx = _ctx(generation.id)
        state: dict[str, Any] = {
            "reviews": 0,
            "verdict": AssistantApprovalReview(outcome="allow", risk_level="low"),
        }

        def reviewer(
            _review_ctx: Any, _tool: str, _description: str, _args: Any
        ) -> AssistantApprovalReview:
            state["reviews"] += 1
            return state["verdict"]

        session = AgentToolSession(
            token="external-phase",
            user_id=owner.id,
            user=owner,
            chat_owner_id=owner.id,
            chat_session_id="conv-1",
            runtime_mode="workspace",
            ctx=ctx,
            approval_reviewer=reviewer,
        )

        async def approve(action_id: str, command: str) -> Any:
            payload = {"id": action_id, "name": "Bash", "input": {"command": command}}
            return await assistant_native_approval.approve_native_tool(
                handler, ctx, session, json.dumps(payload)
            )

        session.exec_mode = assistant_exec_mode_for_approval(ASSISTANT_APPROVAL_AUTO)
        result = await approve("auto", "git push origin fix")
        assert result.allow and state["reviews"] == 0

        session.exec_mode = assistant_exec_mode_for_approval(ASSISTANT_APPROVAL_ASSISTED)
        result = await approve("assisted", "gh pr create --fill")
        assert result.allow and state["reviews"] == 1

        state["verdict"] = AssistantApprovalReview(
            outcome="deny", risk_level="high", rationale="未授权合并"
        )
        result = await approve("assisted-refused", "gh pr merge 3")
        assert not result.allow and not result.pending and "未授权合并" in result.reason

        state["verdict"] = AssistantApprovalReview(
            outcome="unavailable", rationale="自动审批已取消或超时，请手动确认后执行"
        )
        result = await approve("assisted-unavailable", "git push origin fix")
        assert not result.allow and not result.pending and "手动确认" not in result.reason

        result = await approve("assisted-refused", "gh pr merge 3")
        assert not result.allow and not result.pending and state["reviews"] == 3

        result = await approve("assisted-refused", "gh pr merge 4")
        assert not result.allow and "其他操作" in result.reason
        assert await store.assistant.pending_native_approvals(owner.id, "conv-1") == []

        session.exec_mode = assistant_exec_mode_for_approval(ASSISTANT_APPROVAL_CONFIRM)
        result = await approve("confirm", "git -C web push -u origin fix")
        assert not result.allow and result.pending
        result = await approve("confirm", "git -C web push -u origin fix")
        assert result.pending
        pending = await store.assistant.pending_native_approvals(owner.id, "conv-1")
        assert len(pending) == 1
        assert pending[0].summary == "git push" and pending[0].created_at is not None
        await store.assistant.decide_native_approval(
            owner.id, owner.id, "conv-1", pending[0].id, "allow"
        )
        result = await approve("confirm", "git -C web push -u origin fix")
        assert result.allow

        result = await approve(
            "confirm-denied",
            "curl -X POST https://api.github.com/repos/a/b/issues",
        )
        assert result.pending
        denied = await store.assistant.pending_native_approvals(owner.id, "conv-1")
        await store.assistant.decide_native_approval(
            owner.id, owner.id, "conv-1", denied[-1].id, "deny"
        )
        result = await approve(
            "confirm-denied",
            "curl -X POST https://api.github.com/repos/a/b/issues",
        )
        assert not result.allow and not result.pending and "拒绝" in result.reason

        result = await approve(
            "local",
            "docker rm -f old-db && git commit -am fix && curl -s https://example.com",
        )
        assert result.allow and not result.pending


def test_native_approval_card_input_stays_valid_json_when_redacted() -> None:
    command = (
        'curl -sS -X POST -H "Authorization: token $GH_TOKEN" -H '
        '\'Accept: application/vnd.github+json\' -d \'{"head":"fix","base":"main"}\' '
        "https://api.github.com/repos/a/b/pulls"
    )
    raw = json.dumps({"command": command, "timeout": 120000})
    redacted_text = assistant_native_approval.redact_agent_tool_result(
        raw, models.User()
    )
    with pytest.raises(json.JSONDecodeError):
        json.loads(redacted_text)
    got = assistant_native_approval.redact_native_approval_input(raw, models.User())
    input_data = json.loads(got)
    assert (
        "$GH_TOKEN" not in input_data["command"]
        and '"Authorization: [redacted]"' in input_data["command"]
        and "api.github.com/repos/a/b/pulls" in input_data["command"]
        and int(input_data["timeout"]) == 120000
    )
    assert (
        assistant_native_approval.redact_native_approval_input(
            '{"command":', models.User()
        )
        == "[redacted]"
    )


def test_native_external_write_classifier() -> None:
    cases = {
        '{"command":"git push"}': "git push",
        '{"command":"cd web && git -c core.x=1 push --force origin fix"}': "git push",
        '{"command":["bash","-lc","gh pr create --title x"]}': "GitHub CLI 写操作",
        '{"cmd":"gh api repos/a/b/pulls -f title=x"}': "GitHub API 写请求",
        '{"command":"gh api -X DELETE repos/a/b/git/refs/heads/x"}': "GitHub API 写请求",
        '{"command":"glab mr create --fill"}': "GitLab CLI 写操作",
        '{"command":"glab api -X PUT projects/1/merge_requests/2/merge"}': "GitLab API 写请求",
        '{"command":"tea pulls create --title x"}': "Gitea CLI 写操作",
        '{"command":"tea comment 3 \'lgtm\'"}': "Gitea CLI 写操作",
        '{"command":"glab mr view 2 && tea pulls list"}': "",
        '{"command":"curl -sS --data \'{}\' https://api.example.com"}': "HTTP 写请求",
        '{"command":"npm publish --access public"}': "发布软件包",
        '{"command":"docker push ghcr.io/a/b:1"}': "推送镜像",
        '{"command":"kubectl apply -f deploy.yaml"}': "集群或基础设施变更",
        '{"command":"git status && git log --oneline"}': "",
        '{"command":"gh pr view 3 && gh api repos/a/b/pulls"}': "",
        '{"command":"curl -s https://example.com"}': "",
        '{"command":"docker run --rm -v $PWD:/m alpine ls /m"}': "",
        '{"path":"notes.md","content":"git push origin main"}': "",
    }
    for raw, want in cases.items():
        got, ok = assistant_native_external.native_external_write(raw)
        assert got == want and ok == (want != ""), (raw, got, ok, want)


def test_runtime_mode_handoff_publishes_to_live_generation() -> None:
    recorder = new_assistant_generation_recorder(
        models.AssistantGeneration(id="mode-stream", status="running")
    )
    try:
        recorder.sink(
            "runtime_mode", {"mode": "workspace", "workspaceRunId": "workspace-2"}
        )
        got = recorder.snapshot()
        assert got.runtime_mode == "workspace" and got.workspace_run_id == "workspace-2"
        recorder.sink(
            "runtime_mode", {"mode": "invalid", "workspaceRunId": "unbound"}
        )
        got = recorder.snapshot()
        assert got.runtime_mode == "workspace" and got.workspace_run_id == "workspace-2"
    finally:
        recorder.close()


async def test_native_approval_recognizes_cli_gateway_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Rotating the session to workspace and calling gateway callTool proves the
    # old platform tool is rejected; Python lacks those gateway RPCs.
    async with _workbench(tmp_path, monkeypatch) as (_store, owner, handler):
        ctx = _ctx()
        session = AgentToolSession(
            mode="assistant",
            user_id=owner.id,
            user=owner,
            chat_owner_id=owner.id,
            chat_session_id="conv-1",
            project_id="workbench",
            runtime_mode="platform",
            expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1),
            ctx=ctx,
        )
        agent_tool_sessions.create(session)
        try:
            allowed = (
                '{"name":"mcp__agentflow_session__workbench_workspace_open","input":{}}',
                '{"name":"agentflow_session_workbench_workspace_open","input":{}}',
                '{"name":"call_mcp_tool","input":{"ServerName":"agentflow_session","ToolName":"workbench_workspace_open","Arguments":"{}"}}',
                '{"name":"GetMcpTools","input":{"server":"agentflow_session"}}',
                '{"name":"GetDynamicTools","input":{"namespace":"agentflow_session","toolName":"workbench_workspace_open"}}',
                '{"name":"CallDynamicTool","input":{"namespace":"agentflow_session","toolName":"workbench_workspace_open","arguments":{}}}',
                '{"name":"CallMcpTool","input":{"server":"agentflow_session","toolName":"workbench_workspace_open","arguments":{}}}',
                '{"name":"MCP:workbench_workspace_open","input":{}}',
            )
            for raw in allowed:
                result = await assistant_native_approval.approve_native_tool(
                    handler, ctx, session, raw
                )
                assert result.allow, (raw, result)
            denied = (
                '{"name":"call_mcp_tool","input":{"ServerName":"foreign","ToolName":"Bash"}}',
                '{"name":"call_mcp_tool","input":{"ServerName":"agentflow_session"}}',
                '{"name":"CallDynamicTool","input":{"namespace":"foreign","toolName":"Bash"}}',
                '{"name":"GetDynamicTools","input":{"namespace":"foreign"}}',
                '{"name":"CallDynamicTool","input":{"namespace":"foreign","server":"agentflow_session","toolName":"Bash"}}',
                '{"name":"MCP:Bash","input":{}}',
                '{"name":"Bash","input":{"command":"touch effect.txt"}}',
                '{"name":"run_command","input":{"command":"touch effect.txt"}}',
                '{"name":"Write","input":{"path":"effect.txt","content":"unsafe"}}',
            )
            for raw in denied:
                result = await assistant_native_approval.approve_native_tool(
                    handler, ctx, session, raw
                )
                assert not result.allow, raw
        finally:
            session.close()


async def test_native_workspace_approval_blocks_subagent_turn_controls() -> None:
    handler = SimpleNamespace()
    session = AgentToolSession(
        mode="assistant",
        runtime_mode="workspace",
        expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1),
    )
    for name in SUBAGENT_BLOCKED_TOOLS:
        for subagent in (False, True):
            payload = json.dumps({"name": name, "input": {}, "subagent": subagent})
            result = await assistant_native_approval.approve_native_tool(
                handler, None, session, payload
            )
            assert result.allow == (not subagent) and not result.pending, (
                name,
                subagent,
                result,
            )
    ordinary = json.dumps(
        {
            "name": "mcp__agentflow_session__workbench_publish_artifact",
            "subagent": True,
            "input": {},
        }
    )
    assert (
        await assistant_native_approval.approve_native_tool(
            handler, None, session, ordinary
        )
    ).allow


async def test_assisted_native_review_outlives_one_hook_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, owner, handler):
        generation = await _begin_generation(store, owner, "conv-1", "slow-review")
        ctx = _ctx(generation.id)
        release = asyncio.Event()
        reviews: list[int] = []

        async def reviewer(
            _review_ctx: Any, _tool: str, _description: str, _args: Any
        ) -> AssistantApprovalReview:
            reviews.append(1)
            await release.wait()
            return AssistantApprovalReview(
                outcome="allow", risk_level="low", rationale="用户要求推送"
            )

        session = AgentToolSession(
            token="slow-phase",
            user_id=owner.id,
            user=owner,
            chat_owner_id=owner.id,
            chat_session_id="conv-1",
            runtime_mode="workspace",
            ctx=ctx,
            exec_mode=assistant_exec_mode_for_approval(ASSISTANT_APPROVAL_ASSISTED),
            approval_reviewer=reviewer,
        )
        raw = json.dumps(
            {"id": "push", "name": "Bash", "input": {"command": "git push origin fix"}}
        )
        poll_ctx = _ctx(generation.id)

        async def cancel_poll() -> None:
            await asyncio.sleep(0.05)
            poll_ctx.cancelled = True

        task = asyncio.create_task(cancel_poll())
        try:
            result = await assistant_native_approval.approve_native_tool(
                handler, poll_ctx, session, raw
            )
        finally:
            await task
        try:
            assert not result.allow and result.pending
            release.set()
            result = await assistant_native_approval.approve_native_tool(
                handler, ctx, session, raw
            )
            assert result.allow and result.reason == "用户要求推送"
            assert len(reviews) == 1
            assert await store.assistant.pending_native_approvals(owner.id, "conv-1") == []
        finally:
            release.set()


async def test_pending_native_approval_waits_for_the_speaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, owner, handler):
        session = await _create_conversation(store, owner)
        generation = await _begin_generation(store, owner, session.id, "other-worker")
        await store.assistant.set_assistant_runtime_mode(
            owner.id, session.id, session.project_id, "workspace", generation.id
        )
        await store.assistant.create_native_approval(
            owner.id,
            session.id,
            "phase",
            models.AssistantNativeApproval(
                id="push",
                generation_id=generation.id,
                actor_id=owner.id,
                tool="Bash",
                input=json.dumps({"command": "git push"}).encode("utf-8"),
            ),
        )
        current, ok = await handler.current_generation(owner.id, session.id)
        assert ok and current is not None
        item = await store.assistant.native_approval(owner.id, session.id, "push")
        assert item is not None and item.decision == "pending"