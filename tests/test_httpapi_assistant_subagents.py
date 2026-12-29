"""HTTP API assistant subagent tests.

Documented gap: ``TestPersonalConversationRunsInItsOwnRootWithProjectSkills``
drives the chat HTTP handler with a temporary POSIX ``#!/bin/sh`` CodeBuddy
binary via ``AGENTFLOW_CODEBUDDY_BIN``. The Python ``AssistantHandlers.chat``
uses an injected ``generate`` callable and does not execute that CLI script or
wire conversation-root asset staging into the chat handler; the root path
behavior and project/shared skill installation are covered by the tests below.
``TestRoleDeliverablesAreCollectedWhenTheDispatchEnds`` exercises
``collect_role_deliverables`` with a fake workspace gateway because the full
gateway/workspace lease harness is host-specific; the helper logic (deliverable
steps, required failure, per-turn cap bypass and invalid-path skip) is covered.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request

from hhcortex.domain import models
from hhcortex.httpapi import (
    agent_tool_session,
    assistant_activity,
    assistant_background_tasks,
    assistant_engine_agentcli,
    assistant_session,
    assistant_stream,
    assistant_subagents,
    assistant_workspace,
)
from hhcortex.httpapi import (
    auth_context as ac,
)
from hhcortex.httpapi import (
    server as server_module,
)
from hhcortex.httpapi.assistant import AssistantHandlers
from hhcortex.httpapi.space_artifacts import workbench_attachment_dir
from hhcortex.repo import open_test
from hhcortex.repo.catalog_files import SkillFileInput
from hhcortex.runtime import conversation_assets, conversation_process


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "AGENTFLOW_AUTH_REQUIRED",
        "AGENTFLOW_ASSISTANT_SESSION_DIR",
        "AGENTFLOW_CONVERSATION_DIR",
        "AGENTFLOW_CODEBUDDY_BIN",
    ):
        monkeypatch.delenv(name, raising=False)


def _request(
    method: str = "GET",
    path: str = "/",
    query: str = "",
    body: bytes = b"",
    *,
    user: Any = None,
) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "root_path": "",
        "query_string": query.encode("utf-8"),
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
        "state": {},
    }
    if user is not None:
        ac.set_request_user(scope, user)
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def _auth(owner: Any) -> Any:
    return ac.domain_user_to_auth(owner)


@asynccontextmanager
async def _workbench(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Any, Any, Any, Any]]:
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("AGENTFLOW_AUTH_REQUIRED", "true")
    store = await open_test()
    try:
        await store.users.put_user(
            models.User(login_name="wb-owner", chinese_name="WB Owner")
        )
        owner = await store.users.user_by_login_name("wb-owner")
        await store.projects.put_project(
            models.Project(id="workbench", name="Workbench", owner_id=owner.id)
        )
        server = server_module.new_server(store=store, docker_ready=False)
        handler = AssistantHandlers(server)
        yield store, owner, server, handler
    finally:
        await store.close()


def _asset_req(
    project_id: str,
    *,
    model: str = "",
    roles: list[Any] | None = None,
    skills: list[Any] | None = None,
    workspace_mode: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        project_id=project_id,
        model=model,
        roles=list(roles or []),
        skills=list(skills or []),
        workspace_mode=workspace_mode,
        attachment_ids={},
        attachment_owners={},
        referenced_issue_ids=[],
    )


def _prepare_req(
    project_id: str,
    *,
    model: str = "",
    language: str = "zh",
    messages: list[Any] | None = None,
    refs: list[Any] | None = None,
    session_id: str = "",
) -> SimpleNamespace:
    if messages is None:
        messages = [
            SimpleNamespace(
                role="user",
                content="看看",
                references=list(refs or []),
                attachments=[],
            )
        ]
    return SimpleNamespace(
        project_id=project_id,
        language=language,
        model=model,
        approval_mode="",
        run_id="",
        session_id=session_id,
        skills=[],
        roles=[],
        messages=messages,
    )


def _event_get(event: Any, name: str, default: Any = "") -> Any:
    if isinstance(event, dict):
        if name in event:
            return event[name]
        camel = {
            "agent_id": "agentId",
            "task_id": "taskId",
            "tool_use_id": "toolUseId",
        }.get(name, name)
        return event.get(camel, default)
    return getattr(event, name, default)


# ---------------------------------------------------------------------------
# Conversation roots and workbench project context


def test_conversation_roots_follow_conversation_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sessions = tmp_path / "sessions"
    conversations = tmp_path / "conversations"
    sessions.mkdir()
    conversations.mkdir()
    monkeypatch.setenv("AGENTFLOW_ASSISTANT_SESSION_DIR", str(sessions))

    def under(root: str, base: Path, kind: str) -> bool:
        path = Path(root)
        return path.parent.name == kind and path.parent.parent == base

    for unset in ("", "  "):
        monkeypatch.setenv("AGENTFLOW_CONVERSATION_DIR", unset)
        assert under(
            assistant_session.assistant_conversation_root(7, "s"),
            sessions,
            "conversations",
        )
        assert under(
            assistant_session.assistant_shared_session_root("s"), sessions, "shared"
        )
    monkeypatch.setenv("AGENTFLOW_CONVERSATION_DIR", str(conversations))
    assert under(
        assistant_session.assistant_conversation_root(7, "s"),
        conversations,
        "conversations",
    )
    assert under(
        assistant_session.assistant_shared_session_root("s"),
        conversations,
        "shared",
    )
    for path in (
        assistant_session.assistant_session_root(7),
        assistant_session.assistant_cli_home(7),
        workbench_attachment_dir(7),
    ):
        assert path.startswith(str(sessions) + os.sep), path

    native = Path(assistant_session.assistant_conversation_root(7, "s")) / "home" / "state"
    attachment = Path(workbench_attachment_dir(7)) / "kept.bin"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"x")
    attachment.parent.mkdir(parents=True)
    attachment.write_bytes(b"x")
    assistant_session.delete_assistant_cli_session(7, "s")
    assert not Path(assistant_session.assistant_conversation_root(7, "s")).exists()
    assert attachment.exists()


async def test_project_conversation_isolates_references_and_offers_project_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, owner, _server, handler):
        await store.projects.put_project(
            models.Project(id="other", name="Other", owner_id=owner.id)
        )
        for role in (
            models.AgentDefinition(id="dev", name="开发", project_id="workbench", prompt="实现"),
            models.AgentDefinition(id="ops", name="运维", project_id="other", prompt="部署"),
            models.AgentDefinition(
                id="reviewer", name="评审", project_id="other", shared=True, prompt="评审"
            ),
        ):
            await store.catalog.put_agent(role)
        await store.issues.put_issue(
            models.Issue(id="other-issue", title="别的需求", project_id="other")
        )
        request = _request("POST", "/", user=_auth(owner))

        async def prepare(project: str, *refs: Any) -> SimpleNamespace:
            req = _prepare_req(project, refs=list(refs))
            await handler.prepare_workbench_context(request, req, owner)
            return req

        req = await prepare("workbench")
        assert len(req.roles) == 1 and req.roles[0].role.id == "dev"
        assert "当前 CLI 的原生子 Agent 工具" in req.context_text
        for ref in (
            models.AssistantReference(type="agent", id="ops"),
            models.AssistantReference(type="issue", id="other-issue"),
        ):
            with pytest.raises(PermissionError):
                await prepare("workbench", ref)
        req = await prepare(
            "workbench", models.AssistantReference(type="agent", id="reviewer")
        )
        assert len(req.roles) == 2
        await prepare(
            "", models.AssistantReference(type="issue", id="other-issue")
        )


async def test_pi_role_mention_runs_in_the_current_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, user, _server, handler):
        role = models.AgentDefinition(
            id="review",
            name="Review",
            project_id="workbench",
            description="Review for regressions.",
            prompt="Review the requested changes.",
            rules=["review-rule"],
            skills=["review-guide"],
        )
        history = models.AgentDefinition(
            id="history",
            name="History",
            project_id="workbench",
            prompt="Historical role only.",
        )
        await store.catalog.put_agent(role)
        await store.catalog.put_agent(history)
        await store.catalog.put_rule(
            models.RuleDefinition(
                id="review-rule",
                name="Evidence",
                project_id="workbench",
                content="Cite the line for each finding.",
            )
        )
        await store.catalog.put_skill(
            models.SkillDefinition(
                id="review-guide",
                name="Review guide",
                project_id="workbench",
                content="Use the review checklist.",
            )
        )
        await store.assistant.put_assistant_preferences(
            user.id, models.AssistantPreferences(proactive_roles=True)
        )

        class _RoleAssetEngine:
            async def role_assets(
                self, role: Any, project_id: str, user_id: int
            ) -> Any:
                del project_id, user_id
                rules = []
                for rule_id in role.rules or []:
                    rule = await store.catalog.rule(rule_id)
                    if rule is not None:
                        rules.append(rule)
                skills = []
                for skill_id in role.skills or []:
                    skill = await store.catalog.skill(skill_id)
                    if skill is not None:
                        skills.append(skill)
                return SimpleNamespace(rules=rules, skills=skills, skill_files={})

        handler.engine = _RoleAssetEngine()
        for model in ("pi:fixture", "codex:fixture"):
            request = _request("POST", "/", user=_auth(user))
            messages = [
                SimpleNamespace(
                    role="user",
                    content="Previous task",
                    references=[models.AssistantReference(type="agent", id=history.id)],
                    attachments=[],
                ),
                SimpleNamespace(
                    role="assistant", content="Done", references=[], attachments=[]
                ),
                SimpleNamespace(
                    role="user",
                    content="Please review",
                    references=[
                        models.AssistantReference(type="agent", id=role.id),
                        models.AssistantReference(type="agent", id=role.id),
                    ],
                    attachments=[],
                ),
            ]
            req = _prepare_req(
                "workbench", model=model, language="en", messages=messages
            )
            await handler.prepare_workbench_context(request, req, user)
            text = req.context_text
            if model != "pi:fixture":
                assert "Delegate to those subagents using the current CLI's native tools." in text
                continue
            for want in (
                "Do the work in this session",
                role.description,
                role.prompt,
                "Cite the line for each finding.",
                "Load the role's bound skills when needed. review-guide",
            ):
                assert want in text, want
            for unwanted in (
                "Delegate to those subagents",
                "Delegate substantial role-specific work",
                "role-review",
                history.prompt,
            ):
                assert unwanted not in text, unwanted
            assert text.count(role.prompt) == 1
            prefs = await store.assistant.assistant_preferences(user.id)
            assert prefs.proactive_roles


# ---------------------------------------------------------------------------
# Skills


async def test_skill_mentions_are_scoped_hinted_and_written_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, user, _server, handler):
        await store.projects.put_project(
            models.Project(id="other", name="Other", owner_id=user.id)
        )
        for skill in (
            models.SkillDefinition(
                id="lint", name="代码检查", project_id="workbench", content="检查"
            ),
            models.SkillDefinition(
                id="Shared_Doc", name="写文档", project_id="other", shared=True, content="文档"
            ),
            models.SkillDefinition(
                id="deploy", name="部署", project_id="other", content="部署"
            ),
        ):
            await store.catalog.put_skill(skill)
        request = _request(
            "GET",
            "/api/assistant/references",
            query="projectId=workbench&type=skill",
            user=_auth(user),
        )
        response = await handler.workbench_references(request)
        assert response.status_code == 200
        found = json.loads(response.body)
        ids = {item.get("id") for item in found}
        assert "lint" in ids and "Shared_Doc" in ids and "deploy" not in ids

        req = _prepare_req(
            "workbench",
            messages=[
                SimpleNamespace(
                    role="user",
                    content="写一下",
                    references=[models.AssistantReference(type="skill", id="Shared_Doc")],
                    attachments=[],
                )
            ],
        )
        await handler.prepare_workbench_context(
            _request("POST", "/", user=_auth(user)), req, user
        )
        assert "skill=shareddoc" in req.context_text
        assert req.messages[0].references[0].name == "写文档"

        root = tmp_path / "skills-home"
        plain = _asset_req("workbench")
        await handler.write_conversation_assets(str(root), plain, None)
        skills_dir = root / "home" / ".codebuddy" / "skills"
        for name in ("lint", "shareddoc"):
            assert (skills_dir / name / "SKILL.md").exists(), name
        assert not (skills_dir / "deploy" / "SKILL.md").exists()

        req.messages[0].references = [
            models.AssistantReference(type="skill", id="deploy")
        ]
        with pytest.raises(PermissionError):
            await handler.prepare_workbench_context(
                _request("POST", "/", user=_auth(user)), req, user
            )
        run = models.Run(
            workflow_snapshot=models.WorkflowDefinition(
                nodes=[models.WorkflowNode(id="n", agent_id="dev")]
            )
        )
        await store.catalog.put_agent(
            models.AgentDefinition(
                id="dev", name="开发", project_id="workbench", skills=["lint"]
            )
        )
        assert await handler.task_reference_allowed(run, "skill", "lint")
        assert not await handler.task_reference_allowed(run, "skill", "Shared_Doc")


async def test_every_shared_skill_is_installed_with_its_skill_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, user, _server, handler):
        for project in ("docs", "ops"):
            await store.projects.put_project(
                models.Project(id=project, name=project, owner_id=user.id)
            )
        runbook = models.SkillDefinition(
            id="ops-runbook",
            name="ops-runbook",
            project_id="ops",
            shared=True,
            content="runbook",
            files={"scripts/check.sh": "echo ok"},
        )
        for skill in (
            models.SkillDefinition(id="own", name="own", project_id="workbench", content="own"),
            models.SkillDefinition(
                id="docs-writer", name="docs-writer", project_id="docs", shared=True, content="write"
            ),
            models.SkillDefinition(
                id="docs-draft", name="docs-draft", project_id="docs", content="draft"
            ),
            runbook,
            models.SkillDefinition(
                id="ops-secret", name="ops-secret", project_id="ops", content="secret"
            ),
        ):
            await store.catalog.put_skill(skill)
        asset = bytes([0, 1, 2, 255])
        skill_md = (
            b"---\nname: ops-runbook\ndescription: run the ops checks\n---\n"
            b"Run scripts/check.sh.\n"
        )
        await store.catalog.put_skill_files(
            "ops-runbook",
            [
                SkillFileInput(path="SKILL.md", content=skill_md, mode=0o644),
                SkillFileInput(path="assets/check.bin", content=asset, mode=0o644),
            ],
        )
        stored = await store.catalog.skill("ops-runbook")
        assert stored is not None
        wants = {
            "workbench": {
                "own": True,
                "docs-writer": True,
                "ops-runbook": True,
                "repository-navigation": True,
                "docs-draft": False,
                "ops-secret": False,
            },
            "": {
                "own": False,
                "docs-writer": True,
                "ops-runbook": True,
                "repository-navigation": True,
                "docs-draft": False,
                "ops-secret": False,
            },
        }
        for project, want in wants.items():
            for mentioned in (False, True):
                req = _asset_req(
                    project, skills=[stored] if mentioned else []
                )
                root = tmp_path / f"{project or 'personal'}-{mentioned}"
                await handler.write_conversation_assets(str(root), req, None)
                directory = root / "home" / ".codebuddy" / "skills"
                got = {entry.name for entry in directory.iterdir()}
                for name, installed in want.items():
                    assert (name in got) == installed, (project, mentioned, name, got)
                content = (directory / "ops-runbook" / "SKILL.md").read_bytes()
                assert b"Run scripts/check.sh." in content
                for path, expected in (
                    ("assets/check.bin", asset),
                    ("scripts/check.sh", b"echo ok"),
                ):
                    target = directory / "ops-runbook" / Path(path)
                    if mentioned:
                        assert target.exists() and target.read_bytes() == expected
                    else:
                        assert not target.exists()


async def test_every_shared_skill_is_installed_however_many_are_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, user, _server, handler):
        await store.projects.put_project(
            models.Project(id="docs", name="docs", owner_id=user.id)
        )
        await store.catalog.put_skill(
            models.SkillDefinition(id="own", name="own", project_id="workbench", content="own")
        )
        await store.catalog.put_skill(
            models.SkillDefinition(
                id="docs-private", name="docs-private", project_id="docs", content="private"
            )
        )
        for index in range(120):
            ident = f"zz-shared-{index:03d}"
            await store.catalog.put_skill(
                models.SkillDefinition(
                    id=ident, name=ident, project_id="docs", shared=True, content=ident
                )
            )
        shared = [
            skill.id
            for skill in await store.catalog.skills()
            if skill.shared and skill.project_id != "workbench"
        ]
        assert len(shared) >= 120
        for project in ("workbench", ""):
            root = tmp_path / (project or "personal")
            await handler.write_conversation_assets(
                str(root), _asset_req(project), None
            )
            entries = (root / "home" / ".codebuddy" / "skills").iterdir()
            got = {entry.name for entry in entries}
            assert ("own" in got) == (project == "workbench")
            assert "docs-private" not in got
            for ident in shared:
                assert ident in got, (project, ident, len(got), len(shared))


# ---------------------------------------------------------------------------
# Stream events, background tasks, filters


def test_subagent_stream_events_carry_their_dispatch() -> None:
    dispatch = assistant_stream.assistant_stream_events(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-1",'
        '"name":"Agent","input":{"subagent_type":"role-qa","description":"补单测","prompt":"x"}}]}}'
    )
    assert len(dispatch) == 1
    assert dispatch[0].subagent == "role-qa"
    assert dispatch[0].parent == ""
    assert dispatch[0].input == "x"
    assert dispatch[0].model == ""
    for raw_input, want in {
        '"model":"claude-sonnet-4-5"': "claude-sonnet-4-5",
        '"model":" lite "': "lite",
        '"model":"default"': "",
        '"model":"inherit"': "",
        '"model":"<synthetic>"': "",
    }.items():
        got = assistant_stream.assistant_stream_events(
            '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-m",'
            '"name":"Agent","input":{"subagent_type":"Explore","prompt":"x",'
            + raw_input
            + "}}]}}"
        )
        assert len(got) == 1 and got[0].model == want, (raw_input, got)
    ran = assistant_stream.assistant_stream_events(
        '{"type":"assistant","parent_tool_use_id":"call-1","message":{"model":'
        '"deepseek-v4.1-flash-ioa","content":[{"type":"text","text":"ok"}]}}'
    )
    assert len(ran) == 2
    assert ran[0].kind == "agentModel"
    assert ran[0].model == "deepseek-v4.1-flash-ioa"
    assert ran[0].parent == "call-1"
    synthetic = assistant_stream.assistant_stream_events(
        '{"type":"assistant","parent_tool_use_id":"call-1","message":{"model":"<synthetic>",'
        '"content":[{"type":"text","text":"ok"}]}}'
    )
    assert len(synthetic) == 1 and synthetic[0].kind == "agentText"
    main = assistant_stream.assistant_stream_events(
        '{"type":"assistant","message":{"model":"deepseek-v4.1-flash-ioa",'
        '"content":[{"type":"text","text":"ok"}]}}'
    )
    assert len(main) == 1 and main[0].kind == "answer"
    roles = [
        assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(id="qa", name="测试工程师")
        )
    ]
    labeled = assistant_subagents.label_role_subagent(dispatch[0], roles)
    assert labeled.role == "测试工程师"
    inner = assistant_stream.assistant_stream_events(
        '{"type":"assistant","parent_tool_use_id":"call-1","message":{"content":['
        '{"type":"thinking","thinking":"先看"},{"type":"text","text":"已补 3 个用例"}]}}'
    )
    assert len(inner) == 2
    assert inner[0].parent == "call-1"
    assert inner[1].kind == "agentText" and inner[1].parent == "call-1"
    done = assistant_stream.assistant_stream_events(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"call-1",'
        '"content":[{"type":"text","text":"已补 3 个用例\\n[Agent ID: agent-b8c88507-5a8e]"}]}]}}'
    )
    assert len(done) == 1
    assert done[0].kind == "toolDone"
    assert done[0].agent_id == "agent-b8c88507-5a8e"
    assert done[0].output == "已补 3 个用例"
    plain = assistant_stream.assistant_stream_events(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"r",'
        '"content":"Agent ID: agent-x1"}]}}'
    )
    assert plain[0].agent_id == "agent-x1"
    other = assistant_stream.assistant_stream_events(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"r",'
        '"content":"secret file body"}]}}'
    )
    assert other[0].output == ""


def test_background_subagents_finish_on_native_task_outcome() -> None:
    tasks = assistant_background_tasks.AssistantBackgroundTasks()
    session = agent_tool_session.AgentToolSession(
        mode=agent_tool_session.AGENT_TOOL_ASSISTANT
    )

    def consume(line: str) -> list[Any]:
        events = assistant_stream.assistant_stream_events_with_tasks(line, tasks)
        for event in events:
            session.track_dispatch(event)
        return events

    consume(
        '{"type":"assistant","message":{"content":['
        '{"type":"tool_use","name":"Agent","id":"cb","input":{"subagent_type":"role-qa","run_in_background":true}},'
        '{"type":"tool_use","name":"Agent","id":"cc","input":{"subagent_type":"general-purpose","run_in_background":true}},'
        '{"type":"tool_use","name":"Agent","id":"fg","input":{"subagent_type":"role-dev"}}]}}'
    )
    consume(
        '{"type":"system","subtype":"task_started","task_id":"agent-aa","task_type":"Agent"}'
    )
    consume(
        '{"type":"system","subtype":"task_started","task_id":"agent-fg","tool_use_id":"fg"}'
    )
    defer_result = consume(
        '{"type":"user","message":{"content":['
        '{"type":"tool_result","tool_use_id":"cb","content":[{"type":"text","text":'
        '"Spawned successfully.\\nagent_id: qa@team\\ntask_id: agent-aa\\nThe agent is running now."}]},'
        '{"type":"tool_result","tool_use_id":"fg","content":"Agent ID: agent-fg\\nDone."}]}}'
    )
    assert len(defer_result) == 1 and _event_get(defer_result[0], "id") == "fg"
    assert session.dispatch_running()
    receipt = consume(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"cc",'
        '"content":"Worker is active."}]},"tool_use_result":{"status":"async_launched","agentId":"ae2a"}}'
    )
    assert len(receipt) == 0
    done = consume(
        '{"type":"system","subtype":"task_updated","task_id":"agent-aa","patch":{"status":"completed"}}'
    )
    assert len(done) == 1
    assert _event_get(done[0], "id") == "cb"
    assert _event_get(done[0], "agent_id") == "agent-aa"
    assert not _event_get(done[0], "failed", False)
    assert session.dispatch_running()
    duplicate = consume(
        '{"type":"system","subtype":"task_notification","task_id":"agent-aa",'
        '"tool_use_id":"cb","status":"completed"}'
    )
    assert len(duplicate) == 0
    report = consume(
        '{"type":"system","subtype":"task_notification","task_id":"agent-aa",'
        '"tool_use_id":"cb","status":"completed","summary":"Verified the file."}'
    )
    assert len(report) == 1
    assert _event_get(report[0], "id") == "cb"
    assert _event_get(report[0], "outcome") == "completed"
    assert _event_get(report[0], "output") == "Verified the file."
    consume(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"TaskStop",'
        '"id":"stop-cc","input":{"task_id":"ae2a"}}]}}'
    )
    stop_receipt = consume(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"stop-cc",'
        '"content":"Stop requested."}]}}'
    )
    assert len(stop_receipt) == 1
    assert _event_get(stop_receipt[0], "id") == "stop-cc"
    assert session.dispatch_running()
    done = consume(
        '{"type":"system","subtype":"task_notification","task_id":"ae2a",'
        '"status":"failed","summary":"Could not read the file"}'
    )
    assert len(done) == 1
    assert _event_get(done[0], "id") == "cc"
    assert _event_get(done[0], "agent_id") == "ae2a"
    assert _event_get(done[0], "failed", False)
    assert not session.dispatch_running()
    consume(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Agent",'
        '"id":"fast","input":{"subagent_type":"test"}}]}}'
    )
    assert (
        len(
            consume(
                '{"type":"system","subtype":"task_notification","task_id":"fast-task",'
                '"status":"completed","summary":"Done before receipt"}'
            )
        )
        == 0
    )
    done = consume(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"fast",'
        '"content":"Worker launched"}]},"tool_use_result":{"isAsync":true,"agentId":"fast-task"}}'
    )
    assert len(done) == 1
    assert _event_get(done[0], "id") == "fast"
    assert _event_get(done[0], "output") == "Done before receipt"
    assert not session.dispatch_running()


def test_stream_filter_keeps_completed_agent_call() -> None:
    stream_filter = assistant_stream.AssistantStreamFilter()
    kept: list[Any] = []
    for line in (
        '{"type":"stream_event","event":{"type":"content_block_start","content_block":'
        '{"type":"tool_use","id":"call-1","name":"Agent","input":{}}}}',
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-1",'
        '"name":"Agent","input":{"subagent_type":"role-fe","description":"梳理入口","prompt":"读 chatbot/src"}}]}}',
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-1",'
        '"name":"Agent","input":{"subagent_type":"role-fe","description":"梳理入口","prompt":"读 chatbot/src"}}]}}',
    ):
        for event in assistant_stream.assistant_stream_events(line):
            if stream_filter.accept(event):
                kept.append(event)
    assert len(kept) == 2
    full = kept[1]
    assert full.subagent == "role-fe"
    assert full.input == "读 chatbot/src"
    assert full.detail == "梳理入口"
    log = assistant_activity.AssistantActivityLog()
    for event in kept:
        log.add(event)
    log.add(
        models.AssistantActivityEvent(kind="toolDone", id="call-1", agent_id="agent-1")
    )
    ids = assistant_subagents.role_agent_ids(
        [models.AssistantMessage(role="assistant", activity=log.snapshot())]
    )
    assert ids["role-fe"] == "agent-1"


def test_activity_log_keeps_subagent_thoughts_apart() -> None:
    log = assistant_activity.AssistantActivityLog()
    log.add(models.AssistantActivityEvent(kind="thinking", text="主"))
    log.add(models.AssistantActivityEvent(kind="thinking", text="子", parent="call-1"))
    log.add(
        models.AssistantActivityEvent(
            kind="agentText", text="汇报", parent="call-1", full=True
        )
    )
    log.add(
        models.AssistantActivityEvent(
            kind="agentText", text="汇报", parent="call-1", full=True
        )
    )
    assert len(log.events) == 3
    assert log.events[0].text == "主"
    assert log.events[1].parent == "call-1"
    assert log.events[2].kind == "agentText"


# ---------------------------------------------------------------------------
# Role agent files, reuse hints and resumed dispatch


def test_resumed_dispatch_names_its_agent_up_front() -> None:
    stream_filter = assistant_stream.AssistantStreamFilter()
    kept: list[Any] = []
    for line in (
        '{"type":"stream_event","event":{"type":"content_block_start","content_block":'
        '{"type":"tool_use","id":"call-2","name":"Agent","input":{}}}}',
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-2",'
        '"name":"Agent","input":{"subagent_type":"role-fe","description":"补充","prompt":"再看样式","resume":"agent-044d4197"}}]}}',
    ):
        for event in assistant_stream.assistant_stream_events(line):
            if stream_filter.accept(event):
                kept.append(event)
    assert len(kept) == 2 and kept[1].agent_id == "agent-044d4197"
    got = assistant_stream.assistant_stream_events(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"c","name":"Agent",'
        '"input":{"subagent_type":"role-fe","prompt":"x","resume":"not an id"}}]}}'
    )
    assert got[0].agent_id == ""


async def test_role_agent_ids_hint_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (store, user, _server, handler):
        await store.catalog.put_agent(
            models.AgentDefinition(
                id="qa", name="测试工程师", project_id="workbench", prompt="测试"
            )
        )

        def activity(ident: str, agent: str, failed: bool) -> list[Any]:
            return [
                models.AssistantActivityEvent(kind="tool", id=ident),
                models.AssistantActivityEvent(
                    kind="tool", id=ident, subagent="role-qa"
                ),
                models.AssistantActivityEvent(
                    kind="toolDone", id=ident, agent_id=agent, failed=failed
                ),
            ]

        session = models.AssistantSession(
            id="reuse",
            project_id="workbench",
            messages=[
                models.AssistantMessage(role="user", content="补单测"),
                models.AssistantMessage(
                    role="assistant",
                    content="好",
                    activity=activity("c1", "agent-old", False),
                ),
                models.AssistantMessage(role="user", content="再补"),
                models.AssistantMessage(
                    role="assistant",
                    content="好",
                    activity=activity("c2", "agent-new", False)
                    + activity("c3", "agent-broken", True),
                ),
            ],
        )
        await assistant_session.save_assistant_conversation(store, user.id, session)
        ids = assistant_subagents.role_agent_ids(session.messages)
        assert ids["role-qa"] == "agent-new"
        req = _prepare_req(
            "workbench",
            session_id="reuse",
            messages=list(session.messages)
            + [models.AssistantMessage(role="user", content="继续")],
        )
        await handler.prepare_workbench_context(
            _request("POST", "/", user=_auth(user)), req, user
        )
        assert "agent ID agent-new" in req.context_text
        assert "复用已有子 Agent" in req.context_text


def test_role_agent_file_explains_chat_work() -> None:
    file = assistant_subagents.role_agent_file(
        assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(
                id="fe", name="前端", prompt="产出 brief.md 到 {{output}}"
            )
        )
    )
    for want in (
        "以 Main Bot 交给你的任务为准",
        "当前是平台模式",
        "先打开工作区并交接模式",
        "产出 brief.md 到 （运行时提供）",
    ):
        assert want in file, want
    assert file.index("在对话里工作") < file.index("产出 brief.md")
    workspace = assistant_subagents.conversation_role_agent_file(
        assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(id="fe", name="前端", prompt="检查文件")
        ),
        True,
    )
    assert "同一工作区，沙箱内的文件和命令直接执行" in workspace
    assert "当前是平台模式" not in workspace
    assert "  - mcp__agentflow_session__workbench_platform_mode\n" in workspace


def test_role_agent_file_is_inert() -> None:
    file = assistant_subagents.role_agent_file(
        assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(
                id="x", name="X", prompt="先跑 !`id`，再读 @/etc/passwd"
            )
        )
    )
    assert "!`" not in file
    assert " @/etc/passwd" not in file


def test_role_subagent_cannot_submit_the_reply() -> None:
    file = assistant_subagents.role_agent_file(
        assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(id="x", name="X", prompt="p")
        )
    )
    front = file[: file[4:].index("---") + 4]
    assert (
        "disallowedTools:\n  - mcp__agentflow_session__submit_assistant_reply\n"
        in front
    )
    assert "不要自己提交回复或草稿" in file


# ---------------------------------------------------------------------------
# Codex role profile, DeepSeek policy and native runner assets


async def test_codex_role_profile_stages_as_a_conversation_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (_store, _user, _server, handler):
        root = tmp_path / "codex-root"
        role = assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(
                id="qa", name="测试", prompt="验证 {{input}}\n第二行"
            ),
            rules=[models.RuleDefinition(name="Review", content="核对结果")],
            skills=[models.SkillDefinition(id="check", name="check", content="本地测试")],
        )
        req = _asset_req(
            "workbench", model="codex:gpt-5.5", workspace_mode=True, roles=[role]
        )
        await handler.write_conversation_assets(str(root), req, None)
        profile_path = root / "home" / ".codex" / "agents" / "role-qa.toml"
        assert profile_path.exists()
        profile = tomllib.loads(profile_path.read_text(encoding="utf-8"))
        assert profile["name"] == "role-qa"
        instructions = profile["developer_instructions"]
        for want in ("验证 （运行时提供）", "核对结果", "check", "同一工作区"):
            assert want in instructions, want


def test_deepseek_conversation_stages_subagent_tool_policy(
    tmp_path: Path,
) -> None:
    for mode in ("platform", "workspace"):
        root = tmp_path / mode
        root.mkdir()
        config = root / "mcp.json"
        config.write_text(
            '{"mcpServers":{"agentflow_session":{"url":"http://127.0.0.1:1/mcp"}}}',
            encoding="utf-8",
        )
        inv = assistant_engine_agentcli.prepare_assistant_agent_cli_invocation(
            "dsh",
            SimpleNamespace(
                bin="dsh",
                root=str(root),
                config=str(config),
                prompt="fixture",
                workspace=(mode == "workspace"),
            ),
        )
        try:
            rel = "home/.dsh/agentflow-mcp.json"
            patch = (root / rel).read_bytes()
            staged = json.loads(patch)
            assert len(staged) == 1 and len(staged[0]["insert"]) == 2
            policy = staged[0]["insert"][1]
            assert policy["id"] == "hhcortex-subagent-tool-policy"
            assert policy["name"].startswith("data:text/javascript;base64,")
            assert policy["config"]["subagentBlockedTools"] == list(
                assistant_subagents.SUBAGENT_BLOCKED_TOOLS
            )
            allowed, _rewrite = conversation_assets.conversation_asset(rel)
            assert allowed
            assert not conversation_assets.conversation_agent_cli_role_asset(rel)
        finally:
            inv.finish(False)


def _conversation_files(root: Path) -> list[Any]:
    files: list[Any] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if not full.is_file() or full.is_symlink():
                continue
            rel = full.relative_to(root).as_posix()
            allowed, rewrite = conversation_assets.conversation_asset(rel)
            if not allowed:
                continue
            files.append(
                conversation_process.ConversationFile(
                    path=rel,
                    data=full.read_bytes(),
                    mode=0o600,
                    rewrite=rewrite,
                )
            )
    return files


async def test_conversation_native_role_assets_reach_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (_store, _user, _server, handler):
        role = assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(
                id="review",
                name="Review",
                prompt="Follow the role's review checklist.",
            ),
            rules=[
                models.RuleDefinition(
                    id="rule", content="Return the review verdict."
                )
            ],
            skills=[
                models.SkillDefinition(id="review-guide", content="Review guide")
            ],
        )
        cases = [
            (
                "cursor",
                "home/.cursor/hhcortex-roles/agents/role-review.md",
                "name: role-review",
            ),
            (
                "opencode",
                "home/.config/opencode/agents/role-review.md",
                "mode: subagent\npermission:",
            ),
            (
                "agy",
                "home/.gemini/config/agents/role-review.md",
                "subagent: true\nmainAgent: false",
            ),
            (
                "kimi",
                "home/.kimi-code/agents/role-review.md",
                "name: role-review",
            ),
            ("zcode", "home/.zcode/agents/role-review.md", "name: role-review"),
            (
                "dsh",
                "home/.dsh/hhcortex-roles/patch.json",
                '"allowedAgentPresets":["hhcortex-default","role-review"]',
            ),
        ]
        for provider, path, metadata in cases:
            source = tmp_path / f"{provider}-source"
            runner = tmp_path / f"{provider}-runner"
            runner.mkdir()
            req = _asset_req(
                "workbench",
                model=provider + ":test",
                roles=[role],
                workspace_mode=True,
            )
            await handler.write_conversation_assets(str(source), req, None)
            files = _conversation_files(source)
            pool = conversation_process.ConversationProcessPool()
            prepared = await pool.handle(
                None,
                str(runner),
                req=conversation_process.ConversationProcessRequest(
                    operation="prepare"
                ),
            )
            assert prepared.role_profile_files
            await pool.handle(
                None,
                str(runner),
                req=conversation_process.ConversationProcessRequest(
                    operation="sync",
                    source_root=str(source),
                    files=files,
                ),
            )
            profile = (runner / Path(path)).read_text(encoding="utf-8")
            for want in (
                metadata,
                role.role.prompt,
                role.rules[0].content,
                role.skills[0].id,
            ):
                assert want in profile, (provider, want, profile)
            if provider != "dsh":
                assert "workbench_platform_mode" in profile, (provider, profile)
            if provider == "cursor":
                manifest = (
                    runner
                    / conversation_assets.CONVERSATION_CURSOR_ROLE_PLUGIN
                    / ".cursor-plugin"
                    / "plugin.json"
                )
                assert manifest.exists()
            req.roles = []
            await handler.write_conversation_assets(str(source), req, None)
            assert not (source / Path(path)).exists(), provider
            await pool.handle(
                None,
                str(runner),
                req=conversation_process.ConversationProcessRequest(
                    operation="resetAssets"
                ),
            )
            assert not (runner / Path(path)).exists(), provider


# ---------------------------------------------------------------------------
# OpenCode task, workspace lock and deliverables


def test_opencode_task_keeps_native_role_identity() -> None:
    event, ok = assistant_stream.assistant_tool_stream_event(
        "call",
        "task",
        '{"description":"Review","subagent_type":"role-review","prompt":"Check changes"}',
    )
    assert ok and event.subagent == "role-review" and event.detail == "Review"


async def test_workspace_stays_while_a_dispatch_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _workbench(tmp_path, monkeypatch) as (_store, owner, _server, handler):
        session = agent_tool_session.AgentToolSession(
            mode=agent_tool_session.AGENT_TOOL_ASSISTANT,
            project_id="workbench",
            user_id=owner.id,
            user=owner,
            chat_session_id="chat-1",
            chat_owner_id=owner.id,
        )
        opened: list[dict[str, Any]] = []

        async def open_stub(ctx: Any, current: Any, args: Any) -> str:
            del ctx, current
            opened.append(dict(args))
            return '{"runId":"workspace-1"}'

        handler.open_conversation_workspace = open_stub

        async def open_workspace() -> Any:
            return await handler.call_main_bot_workspace(
                {},
                session,
                assistant_workspace.WORKSPACE_OPEN_TOOL_NAME,
                {"sandboxProfileId": "generic-docker"},
            )

        for line in (
            '{"type":"stream_event","event":{"type":"content_block_start","content_block":'
            '{"type":"tool_use","id":"call-1","name":"Agent","input":{}}}}',
            '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-1",'
            '"name":"Agent","input":{"subagent_type":"general-purpose","prompt":"x"}}]}}',
        ):
            for event in assistant_stream.assistant_stream_events(line):
                session.track_dispatch(event)
        session.track_dispatch(
            models.AssistantActivityEvent(kind="toolDone", id="inner", parent="call-1")
        )
        with pytest.raises(RuntimeError) as exc_info:
            await open_workspace()
        assert "子 Agent 运行期间" in str(exc_info.value)
        for event in assistant_stream.assistant_stream_events(
            '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"call-1",'
            '"content":"done\\nAgent ID: agent-1"}]}}'
        ):
            session.track_dispatch(event)
        await open_workspace()
        assert opened
        file = assistant_subagents.role_agent_file(
            assistant_subagents.RoleSubagent(
                role=models.AgentDefinition(id="x", name="X", prompt="p")
            )
        )
        assert "  - mcp__agentflow_session__workbench_workspace_open\n" in file


class _DeliverHandler:
    def __init__(self, root: Path) -> None:
        self.root = root

    async def call_main_bot_workspace(
        self, ctx: Any, session: Any, name: str, args: dict[str, Any]
    ) -> str:
        assert name == assistant_workspace.WORKSPACE_ATTACH_INTERNAL
        rel = str(args.get("path") or "")
        path = self.root / rel
        if not path.exists():
            raise RuntimeError("file not found")
        data = path.read_text(encoding="utf-8")
        deliverable = bool(ctx.get("roleDeliverable")) if isinstance(ctx, dict) else False
        session.add_reply_file(
            path.name, "text/markdown", data.encode("utf-8"), limited=not deliverable
        )
        return json.dumps({"attached": path.name})


async def test_role_deliverables_are_collected_when_the_dispatch_ends(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "archive.md").write_text("# 归档\n", encoding="utf-8")
    handler = _DeliverHandler(root)
    session = agent_tool_session.AgentToolSession(
        mode=agent_tool_session.AGENT_TOOL_ASSISTANT, workspace_run_id="run-d"
    )
    for index in range(agent_tool_session.AGENT_REPLY_FILE_LIMIT):
        session.add_reply_file(f"main-{index}.md", "text/markdown", b"x")
    roles = [
        assistant_subagents.RoleSubagent(
            role=models.AgentDefinition(
                id="archiver",
                name="归档",
                artifact_outputs=[
                    models.ArtifactContract(
                        name="archive", path="archive.md", required=True
                    ),
                    models.ArtifactContract(name="plan", path="plan.md"),
                    models.ArtifactContract(
                        name="review", path="review.md", required=True
                    ),
                    models.ArtifactContract(
                        name="escape", path="../secret.md", required=True
                    ),
                ],
            )
        )
    ]
    for event in assistant_stream.assistant_stream_events(
        '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-a",'
        '"name":"Agent","input":{"subagent_type":"role-archiver","prompt":"x"}}]}}'
    ):
        session.track_dispatch(event)
    finished = ""
    for event in assistant_stream.assistant_stream_events(
        '{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"call-a",'
        '"content":"done"}]}}'
    ):
        finished = session.track_dispatch(event) or finished
    assert finished == "role-archiver"
    events = await assistant_subagents.collect_role_deliverables(
        handler, {}, session, "call-a", finished, roles
    )
    steps: list[str] = []
    for event in events:
        assert event.parent == "call-a"
        if event.kind == "tool":
            steps.append(event.text)
    assert "|".join(steps) == "已收集交付物 · archive.md|缺少必需交付物 · review.md"
    assert events[-1].kind == "toolDone" and events[-1].failed
    archived = [
        item for item in session.take_reply_files() if item.name == "archive.md"
    ]
    assert archived and archived[0].data == "# 归档\n".encode()
    assert (
        await assistant_subagents.collect_role_deliverables(
            handler, {}, session, "call-b", "general-purpose", roles
        )
        == []
    )


# ---------------------------------------------------------------------------
# Non-ASCII role names


async def test_role_subagent_name_distinct_for_non_ascii_and_punctuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for ident, want in (
        ("dev", "role-dev"),
        ("real-dev", "role-real-dev"),
        ("Unit_Test", "role-unit-test"),
    ):
        assert assistant_subagents.role_subagent_name(ident) == want
    valid_name = re.compile(r"^role-[a-z0-9]+(-[a-z0-9]+)*$")
    ids = ["测试工程师", "前端开发", "后端架构", "proj-前端", "proj-后端", "---", "___", ""]
    seen: dict[str, str] = {}
    for ident in ids:
        got = assistant_subagents.role_subagent_name(ident)
        assert got != "role-" and valid_name.match(got), ident
        assert got == assistant_subagents.role_subagent_name(ident)
        assert got not in seen, (seen.get(got), ident, got)
        seen[got] = ident
    assert assistant_subagents.role_subagent_name("proj-前端").startswith("role-proj-")

    async with _workbench(tmp_path, monkeypatch) as (_store, _user, _server, handler):
        roles = [
            assistant_subagents.RoleSubagent(
                role=models.AgentDefinition(
                    id="测试工程师", name="测试工程师", prompt="写单测"
                )
            ),
            assistant_subagents.RoleSubagent(
                role=models.AgentDefinition(
                    id="前端开发", name="前端开发", prompt="改页面"
                )
            ),
        ]
        root = tmp_path / "role-names"
        await handler.write_conversation_assets(
            str(root), _asset_req("workbench", roles=roles), None
        )
        agents_dir = root / "home" / ".codebuddy" / "agents"
        entries = list(agents_dir.iterdir())
        assert len(entries) == 2
        for item in roles:
            subagent = assistant_subagents.role_subagent_name(item.role.id)
            data = (agents_dir / f"{subagent}.md").read_text(encoding="utf-8")
            assert "---\nname: " + subagent + "\n" in data
            assert item.role.prompt in data
            labeled = assistant_subagents.label_role_subagent(
                models.AssistantActivityEvent(
                    kind="tool", tool="Agent", subagent=subagent
                ),
                roles,
            )
            assert labeled.role == item.role.name